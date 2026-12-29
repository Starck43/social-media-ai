"""Short server leases for private, browser-only work. No task scheduler side effects."""

import hashlib
import secrets
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects.postgresql import insert

from app.core.database import async_session_maker
from app.models.integrations.browser_folder import browser_folder_runs as runs
from app.models.planner import Task, TaskParticipant
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerUnavailable
from app.types import ActionType

LEASE_TTL = timedelta(seconds=90)
FOLDER_LIMIT = 32


class FolderLimit(Exception):
    """Remove a saved folder before adding another."""


class FolderConflict(Exception):
    """Already running, removed, bound elsewhere, expired or superseded."""


async def _actor(session, tenant_id, user_id):
    # All web member roles, including read-only members, can use personal folders.
    identity = await task_service.action_actor(session, ActionType.VIEW, member_channel="web")
    if identity[:2] != (tenant_id, user_id):
        raise PermissionError
    return identity


async def _compatible(session, row, identity) -> bool:
    from app.services.task_editor_drafts import read_draft
    from app.services.workspace.task_hub import OPEN_STATUSES, may_edit_plan
    from app.web.task_editor import read_editor_plan

    if row.status not in OPEN_STATUSES or not await may_edit_plan(session, row, identity):
        return False
    # A private Documents draft is sufficient. It never authorizes an automated run.
    plan, _ = await read_editor_plan(session, row, identity=identity, detail=True)
    fields = plan or await read_draft(row.id, session=session)
    return fields.get("task_type") == "documents" and not fields.get("plan_readonly")


async def authorize_folder(tenant_id: int, user_id: int, task_id: int | None, folder_id: UUID | None) -> bool:
    """Authorize a bookmark or scope and independently report permission for new scans."""
    async with async_session_maker() as session:
        identity = await _actor(session, tenant_id, user_id)
        if folder_id is not None and not await session.scalar(
            select(runs.c.folder_id).filter_by(
                tenant_id=tenant_id, user_id=user_id, folder_id=folder_id, task_id=task_id
            )
        ):
            raise PlannerUnavailable
        if task_id is None:
            return True
        row = await task_service.execution_task(session, task_id, identity, lock=False)
        return await _compatible(session, row, identity)


def _visible(identity):
    tenant_id, user_id, role = identity
    personal = runs.c.task_id.is_(None)
    if not task_service.action_allowed(identity, ActionType.UPDATE):
        return personal
    # Batch equivalent of can_run for the whole list. Visibility alone includes watchers.
    collaborator = select(TaskParticipant.task_id).where(
        TaskParticipant.tenant_id == tenant_id,
        TaskParticipant.user_id == user_id,
        TaskParticipant.role == "collaborator",
        TaskParticipant.can_run.is_(True),
    )
    runnable = select(Task.id).where(
        Task.tenant_id == tenant_id,
        task_service.visibility(user_id, role),
        or_(Task.owner_user_id == user_id, and_(Task.visibility != "private", Task.id.in_(collaborator))),
    )
    return or_(personal, runs.c.task_id.in_(runnable))


async def folder_status(tenant_id: int, user_id: int, *, paused_only=False) -> list[dict]:
    async with async_session_maker() as session, session.begin():
        own = and_(runs.c.tenant_id == tenant_id, runs.c.user_id == user_id)
        expired = and_(runs.c.state == "running", runs.c.expires_at <= func.clock_timestamp())
        if paused_only:
            # The shell polls on every page. For the usual empty case, one indexed
            # existence check suffices. No row is returned before full authorization.
            pending = select(runs.c.folder_id).where(own, or_(runs.c.state == "paused", expired))
            if not await session.scalar(select(pending.exists())):
                return []
        identity = await _actor(session, tenant_id, user_id)
        scope = and_(own, _visible(identity))
        # PostgreSQL rechecks the predicate after concurrent heartbeats. An expired
        # worker cannot renew even when no page has polled this view yet.
        await session.execute(
            runs.update().where(scope, expired).values(state="paused", lease_hash=None, expires_at=None)
        )
        query = select(runs.c.folder_id, runs.c.task_id, runs.c.state, runs.c.processed, runs.c.incident_id).where(
            scope
        )
        if paused_only:
            query = query.where(runs.c.state == "paused")
        rows = await session.execute(query.order_by(runs.c.folder_id))
        return [
            {
                "folder_id": str(row.folder_id),
                "task_id": row.task_id,
                "processed": row.processed,
                **({"incident_id": str(row.incident_id)} if paused_only else {"state": row.state}),
            }
            for row in rows
        ]


async def paused_folders(tenant_id: int, user_id: int) -> list[dict]:
    try:
        return await folder_status(tenant_id, user_id, paused_only=True)
    except PermissionError:
        return []


async def transition(
    operation: str,
    tenant_id: int,
    user_id: int,
    folder_id: UUID,
    task_id: int | None,
    lease: str,
    processed: int | None,
) -> dict:
    async with async_session_maker() as session, session.begin():
        identity = await _actor(session, tenant_id, user_id)
        key = dict(tenant_id=tenant_id, user_id=user_id, folder_id=folder_id, task_id=task_id)
        if task_id is not None:
            task = await task_service.execution_task(session, task_id, identity)
            if operation == "start" and not await _compatible(session, task, identity):
                # An old incident may outlive a change of task type. Never create a new row on recovery.
                prior = await session.scalar(select(runs.c.state).filter_by(**key).with_for_update())
                if prior not in {"paused", "running"}:
                    raise PlannerUnavailable
        if operation == "remove":
            await session.execute(runs.delete().filter_by(**key))
            return {"state": "removed", "lease": "", "processed": 0}

        if operation == "start":
            # Serialize only this actor's starts. Invisible or revoked tasks cannot
            # consume slots the actor has no right to release.
            await session.execute(select(func.pg_advisory_xact_lock(1808, user_id)))
            saved_count = (
                select(func.count())
                .select_from(runs)
                .where(
                    runs.c.tenant_id == tenant_id,
                    runs.c.user_id == user_id,
                    _visible(identity),
                )
            )
            existing = select(runs.c.folder_id).filter_by(**key)
            if await session.scalar(saved_count) >= FOLDER_LIMIT and not await session.scalar(existing):
                raise FolderLimit
            lease = secrets.token_hex(32)
            state = "running"
            values = dict(
                state=state,
                incident_id=uuid4(),
                lease_hash=hashlib.sha256(lease.encode()).hexdigest(),
                expires_at=func.clock_timestamp() + LEASE_TTL,
            )
            # The PK arbitrates simultaneous first opens. Never rebind an existing
            # folder to a different task, even if the original task is no longer visible.
            statement = (
                insert(runs)
                .values(**key, **values, processed=0)
                .on_conflict_do_update(
                    index_elements=[runs.c.tenant_id, runs.c.user_id, runs.c.folder_id],
                    set_={**values, "processed": case((runs.c.state == "complete", 0), else_=runs.c.processed)},
                    where=and_(
                        runs.c.task_id.is_not_distinct_from(task_id),
                        or_(runs.c.state != "running", runs.c.expires_at <= func.clock_timestamp()),
                    ),
                )
            )
        else:
            state = {"heartbeat": "running", "pause": "paused", "complete": "complete"}[operation]
            values = dict(state=state, processed=processed)
            if state != "complete":
                values["processed"] = func.greatest(runs.c.processed, processed)
            if state == "running":
                values["expires_at"] = func.clock_timestamp() + LEASE_TTL
            else:
                values.update(lease_hash=None, expires_at=None)
            statement = (
                runs.update()
                .filter_by(**key)
                .where(
                    runs.c.state == "running",
                    runs.c.expires_at > func.clock_timestamp(),
                    runs.c.lease_hash == hashlib.sha256(lease.encode()).hexdigest(),
                )
                .values(**values)
            )
        count = await session.scalar(statement.returning(runs.c.processed))
        if count is None:
            raise FolderConflict
        return {"state": state, "lease": lease if state == "running" else "", "processed": count}
