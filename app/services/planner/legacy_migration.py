"""Legacy task compatibility writes and resumable P22-T06 backfill."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, inspect, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant_context import current_tenant_id, is_bypass
from app.models.managers.job_manager import JobManager, valid_job_key
from app.models.planner import (
    LegacyTaskId,
    PlannerTask,
    Task,
    TaskBackfillRecord,
    TaskBackfillRun,
    TaskLink,
)
from app.models.planner.legacy import AGENT_NAMESPACE, PLANNER_NAMESPACE
from app.services.collection.source_deletion import schedule_source_evidence, valid_source_row_id
from app.services.planner import legacy_fingerprint, legacy_identity
from app.services.planner.legacy_identity import (
    LegacyIdentityError,
    LegacyReference,
    _validate_reference,
    resolve_legacy_task,
)
from app.tasks.schedule_storage import ScheduleRetired, require_schedule_storage

if TYPE_CHECKING:
    from app.models.scheduling import AgentTask

# Preserve historical imports for migration scripts and compatibility callers.
_json_default = legacy_fingerprint._json_default
fingerprint = legacy_fingerprint.fingerprint
project_legacy_task = legacy_identity.project_legacy_task


class LegacyMappingConflict(LegacyIdentityError):
    """A legacy key is already bound to another canonical identity."""


class LegacyExecutionTransferred(LegacyMappingConflict):
    """The old schedule no longer owns execution. Resolve its alias read-only."""

    def __init__(self, schedule_id: int):
        super().__init__("execution_transferred")
        self.schedule_id = schedule_id


def _planner_fingerprint(row: PlannerTask) -> str:
    return fingerprint(
        {
            "id": row.id,
            "tenant_id": row.tenant_id,
            "owner_user_id": row.owner_user_id,
            "assignee_id": row.assignee_id,
            "title": row.title_encrypted,
            "description": row.description_encrypted,
            "due_at": row.due_at,
            "due_date": row.due_date,
            "timezone": row.timezone,
            "priority": row.priority,
            "status": row.status,
            "category": row.category,
            "tags": row.tags,
            "contact_id": row.contact_id,
            "parent_id": row.parent_id,
            "series_id": row.series_id,
            "previous_occurrence_id": row.previous_occurrence_id,
            "occurrence_key": row.occurrence_key,
            "occurrence_index": row.occurrence_index,
            "recurrence": row.recurrence,
            "recurrence_source": row.recurrence_source,
            "series_template": row.series_template_encrypted,
            "version": row.version,
            "completed_at": row.completed_at,
        }
    )


def _planner_access_fingerprint(row: PlannerTask) -> str:
    return fingerprint({"owner": row.owner_user_id, "assignee": row.assignee_id, "visibility": "planner"})


def _agent_fingerprint(row: AgentTask) -> str:
    return fingerprint(
        {
            "id": row.id,
            "tenant_id": row.tenant_id,
            "name": row.name,
            "launch_key": row.launch_key,
            "cron_expr": row.cron_expr,
            "job_type": row.job_type,
            "payload": row.payload,
            "is_active": row.is_active,
            "next_run_at": row.next_run_at,
            "last_run_at": row.last_run_at,
            "last_status": row.last_status,
            "agent_scenario_id": row.agent_scenario_id,
            "trigger_type": row.trigger_type,
            "trigger_config": row.trigger_config,
            "action_type": row.action_type,
            "dry_run": row.dry_run,
            "rate_limit_per_hour": row.rate_limit_per_hour,
            "cooldown_seconds": row.cooldown_seconds,
            "launch_fingerprint": row.launch_fingerprint,
            "launch_job_id": row.launch_job_id,
            "last_error": row.last_error,
        }
    )


def _agent_access_fingerprint(row: AgentTask, owner_user_id: int | None, source_ids: list[int] | None = None) -> str:
    return fingerprint(
        {
            "owner": owner_user_id,
            "workspace_visible": True,
            "source_ids": sorted(source_ids or []),
        }
    )


def _timestamp(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


def _require_agent_workspace(tenant_id: int) -> None:
    # Offline backfill can name its workspace explicitly, but cannot override a selection.
    selected = current_tenant_id()
    if (
        is_bypass()
        or not valid_job_key(tenant_id)
        or (selected is not None and (not valid_job_key(selected) or selected != tenant_id))
    ):
        raise LegacyIdentityError("invalid_workspace")


def _agent_reference(row: AgentTask) -> LegacyReference:
    _require_agent_workspace(row.tenant_id)
    if not valid_job_key(row.id):
        raise LegacyIdentityError("invalid_legacy_id")
    return LegacyReference(row.tenant_id, AGENT_NAMESPACE, row.id)


async def _source_ids(session: AsyncSession, schedule, reference: LegacyReference, *, lock: bool) -> list[int]:
    query = schedule_source_evidence(schedule, reference.tenant_id, reference.legacy_id, lock=lock)
    ids = []
    for source_id, available_id in await session.execute(query):
        if available_id is None or not valid_source_row_id(source_id):
            raise LegacyMappingConflict("schedule_source_unavailable")
        ids.append(source_id)
    return ids


async def _agent_source_ids(session: AsyncSession, row: AgentTask, *, for_write: bool = False) -> list[int]:
    reference = _agent_reference(row)
    schedule = await JobManager._schedule_model(session)
    if for_write:
        current = await session.scalar(
            select(schedule)
            .where(schedule.tenant_id == reference.tenant_id, schedule.id == reference.legacy_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if current is not row:
            raise LegacyMappingConflict("schedule_unavailable")
    return await _source_ids(session, schedule, reference, lock=for_write)


def _canonical_values_from_planner(row: PlannerTask) -> dict[str, Any]:
    return {
        "tenant_id": row.tenant_id,
        "owner_user_id": row.owner_user_id,
        "assignee_id": row.assignee_id,
        "title_encrypted": row.title_encrypted,
        "description_encrypted": row.description_encrypted,
        "due_at": row.due_at,
        "due_date": row.due_date,
        "timezone": row.timezone,
        "priority": row.priority,
        "status": row.status,
        "category": row.category,
        "tags": row.tags,
        "contact_id": row.contact_id,
        "parent_id": None,
        "series_id": None,
        "previous_occurrence_id": None,
        "occurrence_key": row.occurrence_key,
        "occurrence_index": row.occurrence_index,
        "recurrence": row.recurrence,
        "recurrence_source": row.recurrence_source,
        "series_template_encrypted": row.series_template_encrypted,
        "version": row.version,
        "completed_at": row.completed_at,
        "visibility": "shared",
    }


def _canonical_values_from_agent(row: AgentTask, owner_user_id: int) -> dict[str, Any]:
    return {
        "tenant_id": row.tenant_id,
        "owner_user_id": owner_user_id,
        "assignee_id": owner_user_id,
        "title_encrypted": row.name,
        "description_encrypted": None,
        "due_at": None,
        "due_date": None,
        "timezone": "UTC",
        "priority": "medium",
        "status": "todo",
        "category": "automation",
        "tags": [],
        "contact_id": None,
        "parent_id": None,
        "series_id": None,
        "previous_occurrence_id": None,
        "occurrence_key": "once",
        "occurrence_index": 0,
        "recurrence": None,
        "recurrence_source": "legacy_agent",
        "series_template_encrypted": json.dumps({"legacy_namespace": AGENT_NAMESPACE, "legacy_id": row.id}),
        "version": 1,
        "completed_at": None,
        "visibility": "shared",
    }


class LegacyCompatibilityWriter:
    """Write one canonical mirror and its legacy alias in the caller's transaction."""

    @staticmethod
    def _database_session(session: AsyncSession) -> bool:
        return isinstance(session, AsyncSession)

    @staticmethod
    def _mirror_query(tenant_id: int, task_id: int):
        # Reusing a cached version can roll back edits committed before the alias lock.
        return (
            select(Task)
            .where(Task.tenant_id == tenant_id, Task.id == task_id)
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def _source_updated_at(session, row):
        if "updated_at" in inspect(row).expired_attributes:
            await session.refresh(row, attribute_names=["updated_at"])
        return row.updated_at

    async def _mapping(self, session, reference: LegacyReference, *, lock: bool = True):
        # Retained aliases remain readable. A detached schedule cannot change
        # a mirror or mark its canonical task deleted after the store retires.
        if lock and reference.namespace == AGENT_NAMESPACE:
            await require_schedule_storage(session)
        query = select(LegacyTaskId).where(
            LegacyTaskId.tenant_id == reference.tenant_id,
            LegacyTaskId.legacy_namespace == reference.namespace,
            LegacyTaskId.legacy_id == reference.legacy_id,
        )
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        mapping = await session.scalar(query)
        if (
            lock
            and reference.namespace == AGENT_NAMESPACE
            and mapping is not None
            and (mapping.details or {}).get("execution_owner") == "task_trigger"
        ):
            raise LegacyExecutionTransferred(reference.legacy_id)
        return mapping

    async def require_agent_writer(self, session: AsyncSession, row: AgentTask) -> None:
        """After the workspace and schedule locks, before any caller-owned mutation."""
        if self._database_session(session):
            await self._mapping(session, _agent_reference(row))

    async def _alias(
        self,
        session,
        *,
        reference: LegacyReference,
        task_id: int,
        source_fingerprint: str,
        access_fingerprint: str,
        source_updated_at,
        details: dict | None = None,
        resolution: str = "mapped",
        resolution_reason: str | None = None,
    ) -> LegacyTaskId:
        mapping = await self._mapping(session, reference)
        if mapping is not None and mapping.task_id is not None and mapping.task_id != task_id:
            raise LegacyMappingConflict("legacy_identity_already_mapped")
        if mapping is None:
            mapping = LegacyTaskId(
                tenant_id=reference.tenant_id,
                legacy_namespace=reference.namespace,
                legacy_id=reference.legacy_id,
                task_id=task_id,
            )
            session.add(mapping)
        mapping.task_id = task_id
        mapping.source_fingerprint = source_fingerprint
        mapping.access_fingerprint = access_fingerprint
        mapping.source_updated_at = source_updated_at
        mapping.resolution = resolution
        mapping.resolution_reason = resolution_reason
        mapping.details = details
        await session.flush()
        return mapping

    async def planner(self, session: AsyncSession, row: PlannerTask) -> Task:
        if not self._database_session(session):
            return row  # Lightweight planner unit doubles have no canonical store.
        reference = _validate_reference(row.tenant_id, PLANNER_NAMESPACE, row.id)
        mapping = await self._mapping(session, reference)
        if mapping is not None:
            task = await session.scalar(self._mirror_query(row.tenant_id, mapping.task_id))
            if task is None:
                raise LegacyMappingConflict("canonical_task_missing")
            self._copy_planner(task, row)
        else:
            task = Task(**_canonical_values_from_planner(row))
            session.add(task)
            await session.flush()
        task.parent_id = await self._canonical_id(session, row.tenant_id, PLANNER_NAMESPACE, row.parent_id)
        task.series_id = await self._canonical_id(session, row.tenant_id, PLANNER_NAMESPACE, row.series_id) or task.id
        task.previous_occurrence_id = await self._canonical_id(
            session, row.tenant_id, PLANNER_NAMESPACE, row.previous_occurrence_id
        )
        await self._alias(
            session,
            reference=reference,
            task_id=task.id,
            source_fingerprint=_planner_fingerprint(row),
            access_fingerprint=_planner_access_fingerprint(row),
            source_updated_at=await self._source_updated_at(session, row),
            details={"source_table": "planner_tasks"},
        )
        await session.flush()
        return task

    @staticmethod
    async def _canonical_id(session, tenant_id: int, namespace: str, legacy_id: int | None) -> int | None:
        if legacy_id is None:
            return None
        mapping = await session.scalar(
            select(LegacyTaskId).where(
                LegacyTaskId.tenant_id == tenant_id,
                LegacyTaskId.legacy_namespace == namespace,
                LegacyTaskId.legacy_id == legacy_id,
                LegacyTaskId.resolution == "mapped",
            )
        )
        return mapping.task_id if mapping is not None else None

    async def agent(
        self,
        session: AsyncSession,
        row: AgentTask,
        *,
        owner_user_id: int | None,
        attach_to_task_id: int | None = None,
        execution_for_task_id: int | None = None,
    ) -> Task | None:
        if not self._database_session(session):
            return None
        source_ids = await _agent_source_ids(session, row, for_write=True)
        reference = _agent_reference(row)
        mapping = await self._mapping(session, reference)
        if owner_user_id is None:
            await self._alias_unresolved(
                session,
                row=row,
                mapping=mapping,
                source_ids=source_ids,
                reason="owner_unproven",
                details={"source_table": "agent_tasks", "job_type": row.job_type},
            )
            return None
        return await self._write_agent(
            session,
            row,
            reference,
            mapping,
            source_ids,
            owner_user_id=owner_user_id,
            attach_to_task_id=attach_to_task_id,
            execution_for_task_id=execution_for_task_id,
        )

    async def _write_agent(
        self,
        session: AsyncSession,
        row: AgentTask,
        reference: LegacyReference,
        mapping: LegacyTaskId | None,
        source_ids: list[int],
        *,
        owner_user_id: int,
        attach_to_task_id: int | None = None,
        execution_for_task_id: int | None = None,
    ) -> Task:
        """The schedule, its links and the alias have already been checked under lock."""
        task = None
        if attach_to_task_id is not None:
            task = await session.scalar(self._mirror_query(row.tenant_id, attach_to_task_id).with_for_update())
            if task is None:
                raise LegacyMappingConflict("linked_canonical_task_missing")
            # The locked planner task serializes assignment creation. An additional
            # schedule owns its own identity and links back to the human work.
            restricted_target = task.id if owner_user_id != task.owner_user_id else None
            occupied = await session.scalar(
                select(LegacyTaskId.id)
                .where(
                    LegacyTaskId.tenant_id == row.tenant_id,
                    LegacyTaskId.legacy_namespace == AGENT_NAMESPACE,
                    LegacyTaskId.legacy_id != row.id,
                    LegacyTaskId.task_id == task.id,
                )
                .limit(1)
            )
            if mapping is None or mapping.task_id != task.id:
                if restricted_target is not None or occupied is not None or (mapping and mapping.task_id is not None):
                    execution_for_task_id = None if restricted_target else task.id
                    attach_to_task_id = None
                    task = None
        else:
            restricted_target = None
        if task is None:
            if mapping is not None and mapping.task_id is not None:
                task = await session.scalar(self._mirror_query(row.tenant_id, mapping.task_id))
                if task is None:
                    raise LegacyMappingConflict("canonical_task_missing")
            else:
                task = Task(**_canonical_values_from_agent(row, owner_user_id))
                session.add(task)
                await session.flush()
        owner_user_id = task.owner_user_id
        attached = attach_to_task_id is not None or bool(mapping and (mapping.details or {}).get("attached"))
        # Standalone schedules start their own series, including mirrors created before T12.
        if not attached and task.series_id is None:
            task.series_id = task.id
        if not attached and task.title_encrypted != row.name:
            task.title_encrypted = row.name
            task.version += 1
        details = {
            "source_table": "agent_tasks",
            "job_type": row.job_type,
            "cron_expr": row.cron_expr,
            "is_active": row.is_active,
            "next_run_at": _timestamp(row.next_run_at),
            "agent_scenario_id": row.agent_scenario_id,
            "payload_keys": sorted((row.payload or {}).keys()),
            "attached": attached,
            "source_ids": source_ids,
        }
        await self._alias(
            session,
            reference=reference,
            task_id=task.id,
            source_fingerprint=_agent_fingerprint(row),
            access_fingerprint=_agent_access_fingerprint(row, owner_user_id, source_ids),
            source_updated_at=await self._source_updated_at(session, row),
            details=details,
        )
        if execution_for_task_id is not None and execution_for_task_id != task.id:
            await self.link_execution(
                session,
                tenant_id=row.tenant_id,
                from_task_id=task.id,
                to_task_id=execution_for_task_id,
                legacy_id=row.id,
                details=details,
            )
        if restricted_target is not None and restricted_target != task.id:
            await self.link(
                session,
                tenant_id=row.tenant_id,
                from_task_id=task.id,
                relation="related",
                to_task_id=restricted_target,
                legacy_id=row.id,
                details={"restricted": True, "reason": "visibility_boundary"},
            )
        return task

    async def refresh_agent(self, session: AsyncSession, row: AgentTask) -> Task | None:
        """Refresh an existing alias after a legacy schedule or receipt write."""

        if not self._database_session(session):
            return None

        source_ids = await _agent_source_ids(session, row, for_write=True)
        reference = _agent_reference(row)
        mapping = await self._mapping(session, reference)
        if mapping is None or mapping.task_id is None:
            return None
        task = await session.scalar(self._mirror_query(row.tenant_id, mapping.task_id))
        if task is None:
            raise LegacyMappingConflict("canonical_task_missing")
        return await self._write_agent(
            session,
            row,
            reference,
            mapping,
            source_ids,
            owner_user_id=task.owner_user_id,
            attach_to_task_id=task.id if (mapping.details or {}).get("attached") else None,
        )

    async def delete_planner(self, session: AsyncSession, row: PlannerTask) -> None:
        if not self._database_session(session):
            return
        # PostgreSQL cascades through all three planner self-references. Resolve
        # their aliases before the delete while the legacy identities still exist.
        affected = (
            select(PlannerTask.id)
            .where(PlannerTask.tenant_id == row.tenant_id, PlannerTask.id == row.id)
            .cte(recursive=True)
        )
        affected = affected.union(
            select(PlannerTask.id)
            .join(
                affected,
                or_(
                    PlannerTask.parent_id == affected.c.id,
                    PlannerTask.series_id == affected.c.id,
                    PlannerTask.previous_occurrence_id == affected.c.id,
                ),
            )
            .where(PlannerTask.tenant_id == row.tenant_id)
        )
        task_ids = select(LegacyTaskId.task_id).where(
            LegacyTaskId.tenant_id == row.tenant_id,
            LegacyTaskId.legacy_namespace == PLANNER_NAMESPACE,
            LegacyTaskId.legacy_id.in_(select(affected.c.id)),
        )
        await session.execute(
            update(Task)
            .where(Task.tenant_id == row.tenant_id, Task.id.in_(task_ids), Task.deleted_at.is_(None))
            .values(deleted_at=datetime.now(timezone.utc))
            .execution_options(synchronize_session=False)
        )

    async def delete_agent(self, session: AsyncSession, row: AgentTask) -> None:
        """Reject stale deletion after checking storage and the current execution owner."""
        await self.require_agent_writer(session, row)
        raise ScheduleRetired("retired_schedule_delete")

    async def _alias_unresolved(
        self,
        session,
        *,
        row: AgentTask,
        mapping: LegacyTaskId | None,
        source_ids: list[int],
        reason: str,
        details: dict,
    ):
        if mapping is not None and mapping.resolution == "mapped":
            return mapping
        if mapping is None:
            mapping = LegacyTaskId(
                tenant_id=row.tenant_id,
                legacy_namespace=AGENT_NAMESPACE,
                legacy_id=row.id,
            )
            # An unresolved alias has no canonical task identity. It is retained
            # only as diagnostic evidence and is never returned by the resolver.
            session.add(mapping)
        mapping.resolution = "unresolved"
        mapping.resolution_reason = reason
        mapping.source_fingerprint = _agent_fingerprint(row)
        mapping.access_fingerprint = _agent_access_fingerprint(row, None, source_ids)
        mapping.source_updated_at = await self._source_updated_at(session, row)
        mapping.details = details
        await session.flush()
        return mapping

    @staticmethod
    def _copy_planner(task: Task, row: PlannerTask):
        for name in (
            "owner_user_id",
            "assignee_id",
            "title_encrypted",
            "description_encrypted",
            "due_at",
            "due_date",
            "timezone",
            "priority",
            "status",
            "category",
            "tags",
            "contact_id",
            "occurrence_key",
            "occurrence_index",
            "recurrence",
            "recurrence_source",
            "series_template_encrypted",
            "version",
            "completed_at",
        ):
            setattr(task, name, getattr(row, name))

    async def link_execution(
        self,
        session: AsyncSession,
        *,
        tenant_id: int,
        from_task_id: int,
        to_task_id: int,
        legacy_id: int | None,
        details: dict | None,
    ) -> TaskLink:
        return await self.link(
            session,
            tenant_id=tenant_id,
            from_task_id=from_task_id,
            relation="execution_for",
            to_task_id=to_task_id,
            legacy_id=legacy_id,
            details=details,
        )

    async def link(
        self,
        session: AsyncSession,
        *,
        tenant_id: int,
        from_task_id: int,
        relation: str,
        to_task_id: int,
        legacy_id: int | None,
        details: dict | None,
    ) -> TaskLink:
        if relation not in {"execution_for", "related"}:
            raise LegacyIdentityError("task_link_relation_invalid")
        if from_task_id == to_task_id:
            raise LegacyIdentityError("task_link_self_reference")
        await require_schedule_storage(session)
        existing = await session.scalar(
            select(TaskLink).where(
                TaskLink.tenant_id == tenant_id,
                TaskLink.from_task_id == from_task_id,
                TaskLink.relation == relation,
                TaskLink.to_task_id == to_task_id,
            )
        )
        if existing is not None:
            return existing
        link = TaskLink(
            tenant_id=tenant_id,
            from_task_id=from_task_id,
            relation=relation,
            to_task_id=to_task_id,
            legacy_namespace=AGENT_NAMESPACE,
            legacy_id=legacy_id,
            details=details,
        )
        session.add(link)
        await session.flush()
        return link


compatibility_writer = LegacyCompatibilityWriter()


def _planner_reference(row: AgentTask) -> int | None:
    payload = row.payload if isinstance(row.payload, dict) else {}
    reference = payload.get("planner_reference")
    if not isinstance(reference, dict) or reference.get("tenant_id") != row.tenant_id:
        return None
    value = reference.get("task_id")
    return value if type(value) is int and value > 0 else None


async def _workspace_owner(session: AsyncSession, tenant_id: int, user_id: int | None) -> int | None:
    if type(user_id) is not int or user_id <= 0:
        return None
    from app.models.identity import User
    from app.models.tenancy import TenantUser

    return await session.scalar(
        select(TenantUser.user_id)
        .join(User, User.id == TenantUser.user_id)
        .where(
            TenantUser.tenant_id == tenant_id,
            TenantUser.user_id == user_id,
            TenantUser.is_active.is_(True),
            User.is_active.is_(True),
        )
    )


async def _proven_agent_owner(session: AsyncSession, row: AgentTask) -> int | None:
    # The payer, a job initiator and IDs supplied in an editable payload
    # establish no ownership of a schedule. A verified brief binds its recipient.
    if row.job_type == "social.brief":
        from app.services.social.brief_schedule import schedule_for_task

        try:
            signed_owner = schedule_for_task(row).user_id
        except ValueError:
            return None
        return await _workspace_owner(session, row.tenant_id, signed_owner)
    return None


class LegacyBackfillService:
    """Bounded, idempotent workspace copy with cursors and reconciliation rows."""

    async def start(self, session: AsyncSession, *, tenant_id: int, watermark: datetime | None = None):
        _require_agent_workspace(tenant_id)
        from app.models import Tenant

        await require_schedule_storage(session)
        if await session.scalar(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update()) is None:
            raise LegacyIdentityError("backfill_workspace_unavailable")
        existing = await session.scalar(
            select(TaskBackfillRun)
            .where(TaskBackfillRun.tenant_id == tenant_id, TaskBackfillRun.status.in_(("running", "paused")))
            .order_by(TaskBackfillRun.id.desc())
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if existing is not None:
            return existing
        run = TaskBackfillRun(
            tenant_id=tenant_id,
            watermark=watermark or datetime.now(timezone.utc),
            planner_cursor=0,
            agent_cursor=0,
            status="running",
            counts={"planner": 0, "agent": 0, "mapped": 0, "replayed": 0, "restricted": 0, "unresolved": 0},
        )
        session.add(run)
        await session.flush()
        return run

    async def process(self, session: AsyncSession, run: TaskBackfillRun, *, limit: int = 100) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise LegacyIdentityError("invalid_backfill_limit")
        if run.status not in {"running", "paused"}:
            raise LegacyIdentityError("backfill_not_resumable")
        _require_agent_workspace(run.tenant_id)

        # Verify the store before touching either cursor, including planner-only batches.
        schedule = await JobManager._schedule_model(session)
        run.status = "running"
        processed = 0
        processed += await self._process_planner(session, run, limit)
        if processed < limit:
            processed += await self._process_agents(session, run, schedule, limit - processed)
        planner_left = await session.scalar(
            select(func.count(PlannerTask.id)).where(
                PlannerTask.tenant_id == run.tenant_id, PlannerTask.id > run.planner_cursor
            )
        )
        agent_left = await session.scalar(
            select(func.count(schedule.id)).where(schedule.tenant_id == run.tenant_id, schedule.id > run.agent_cursor)
        )
        if not planner_left and not agent_left and run.replay_until is None:
            run.replay_until = datetime.now(timezone.utc)
        if processed < limit and not planner_left and not agent_left:
            processed += await self._process_planner(session, run, limit - processed, replay=True)
            if processed < limit:
                processed += await self._process_agents(session, run, schedule, limit - processed, replay=True)
        replay_planner_left = await session.scalar(
            select(func.count(PlannerTask.id)).where(
                PlannerTask.tenant_id == run.tenant_id,
                PlannerTask.id > run.replay_planner_cursor,
                PlannerTask.updated_at > run.watermark,
                PlannerTask.updated_at <= run.replay_until if run.replay_until is not None else True,
            )
        )
        replay_agent_left = await session.scalar(
            select(func.count(schedule.id)).where(
                schedule.tenant_id == run.tenant_id,
                schedule.id > run.replay_agent_cursor,
                schedule.updated_at > run.watermark,
                schedule.updated_at <= run.replay_until if run.replay_until is not None else True,
            )
        )
        if not planner_left and not agent_left and not replay_planner_left and not replay_agent_left:
            used, complete = await self._reconcile_planner_relations(session, run, limit - processed)
            processed += used
            run.status = "completed" if complete else "paused"
            if complete:
                run.completed_at = datetime.now(timezone.utc)
                outcomes = await session.execute(
                    select(TaskBackfillRecord.outcome, func.count())
                    .where(TaskBackfillRecord.tenant_id == run.tenant_id, TaskBackfillRecord.run_id == run.id)
                    .group_by(TaskBackfillRecord.outcome)
                )
                run.counts = {
                    **run.counts,
                    **dict.fromkeys(("mapped", "restricted", "unresolved", "replayed"), 0),
                    **dict(outcomes.all()),
                }
        else:
            run.status = "paused"
        await session.flush()
        return {
            "run_id": run.id,
            "status": run.status,
            "processed": processed,
            "planner_cursor": run.planner_cursor,
            "agent_cursor": run.agent_cursor,
            "counts": dict(run.counts or {}),
        }

    @staticmethod
    async def _locked_batch(session, run, model, cursor: int, limit: int, *, replay: bool = False):
        # A row loaded before a concurrent commit must not supply the fingerprint or version.
        query = select(model).where(model.tenant_id == run.tenant_id, model.id > cursor)
        if replay:
            query = query.where(model.updated_at > run.watermark, model.updated_at <= run.replay_until)
        query = query.order_by(model.id).limit(limit).with_for_update().execution_options(populate_existing=True)
        return list(await session.scalars(query))

    async def _reconcile_planner_relations(self, session, run, limit: int) -> tuple[int, bool]:
        from app.models import CalendarEvent

        tenant_id = run.tenant_id
        counts = dict(run.counts)
        rows = await self._locked_batch(session, run, PlannerTask, counts.get("planner_relation_cursor", 0), limit)
        for row in rows:
            await compatibility_writer.planner(session, row)
            counts["planner_relation_cursor"] = row.id
        run.counts = dict(counts)
        remaining = limit - len(rows)
        if remaining == 0:
            return len(rows), False
        events = list(
            await session.scalars(
                select(CalendarEvent)
                .where(
                    CalendarEvent.tenant_id == tenant_id,
                    CalendarEvent.task_id.is_not(None),
                    CalendarEvent.id > counts.get("event_relation_cursor", 0),
                )
                .order_by(CalendarEvent.id)
                .limit(remaining)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        for event in events:
            counts["event_relation_cursor"] = event.id
            mapping = await session.scalar(
                select(LegacyTaskId).where(
                    LegacyTaskId.tenant_id == tenant_id,
                    LegacyTaskId.legacy_namespace == PLANNER_NAMESPACE,
                    LegacyTaskId.legacy_id == event.task_id,
                    LegacyTaskId.resolution == "mapped",
                )
            )
            if mapping is None:
                continue
            await self._source_link(
                session,
                tenant_id=tenant_id,
                task_id=mapping.task_id,
                source_object_id=event.source_object_id,
                relation="calendar_event",
                details={"calendar_event_id": event.id, "origin": event.origin, "state": event.state},
            )

        run.counts = dict(counts)
        return len(rows) + len(events), len(events) < remaining

    @staticmethod
    async def _source_link(session, *, tenant_id, task_id, source_object_id, relation, details):
        from app.models.planner import TaskSourceLink

        existing = await session.scalar(
            select(TaskSourceLink).where(
                TaskSourceLink.tenant_id == tenant_id,
                TaskSourceLink.task_id == task_id,
                TaskSourceLink.source_object_id == source_object_id,
                TaskSourceLink.relation == relation,
            )
        )
        if existing is None:
            session.add(
                TaskSourceLink(
                    tenant_id=tenant_id,
                    task_id=task_id,
                    source_object_id=source_object_id,
                    relation=relation,
                    details=details,
                )
            )
        else:
            existing.details = details
        await session.flush()

    async def _process_planner(self, session, run, limit: int, *, replay: bool = False) -> int:
        cursor_name = "replay_planner_cursor" if replay else "planner_cursor"
        rows = await self._locked_batch(session, run, PlannerTask, getattr(run, cursor_name), limit, replay=replay)
        for row in rows:
            task = await compatibility_writer.planner(session, row)
            await self._record(
                session,
                run,
                namespace=PLANNER_NAMESPACE,
                legacy_id=row.id,
                task_id=task.id,
                outcome="replayed" if replay or row.updated_at > run.watermark else "mapped",
                source_fingerprint=_planner_fingerprint(row),
                access_fingerprint=_planner_access_fingerprint(row),
                details={"source_updated_at": _timestamp(row.updated_at)},
            )
            setattr(run, cursor_name, row.id)
            if replay:
                self._count(run, "replayed")
            else:
                self._count(run, "planner")
                self._count(run, "replayed" if row.updated_at > run.watermark else "mapped")
        return len(rows)

    async def _process_agents(self, session, run, schedule, limit: int, *, replay: bool = False) -> int:
        cursor_name = "replay_agent_cursor" if replay else "agent_cursor"
        rows = await self._locked_batch(session, run, schedule, getattr(run, cursor_name), limit, replay=replay)
        for row in rows:
            planner_id = _planner_reference(row)
            planner_task = None
            attach_to = None
            execution_for = None
            reason = None
            reference = _agent_reference(row)
            mapping = await compatibility_writer._mapping(session, reference)
            mapped = await resolve_legacy_task(
                session, tenant_id=row.tenant_id, namespace=AGENT_NAMESPACE, legacy_id=row.id
            )
            owner = mapped.owner_user_id if mapped is not None else await _proven_agent_owner(session, row)
            restricted = False
            planner_canonical = None
            if mapping is not None and mapping.task_id is not None and mapped is None:
                reason = "canonical_task_unavailable"
            elif planner_id is not None:
                planner_task = await session.scalar(
                    select(PlannerTask)
                    .where(PlannerTask.tenant_id == row.tenant_id, PlannerTask.id == planner_id)
                    .execution_options(populate_existing=True)
                )
                if planner_task is None:
                    reason = "planner_reference_unavailable"
                else:
                    planner_canonical = await resolve_legacy_task(
                        session, tenant_id=row.tenant_id, namespace=PLANNER_NAMESPACE, legacy_id=planner_task.id
                    )
                    if planner_canonical is None:
                        reason = "planner_reference_unavailable"
                    else:
                        related_count = await session.scalar(
                            select(func.count(schedule.id)).where(
                                schedule.tenant_id == row.tenant_id,
                                schedule.payload["planner_reference"]["task_id"].as_integer() == planner_id,
                            )
                        )
                        if owner is None:
                            # A linked planner task supplies the canonical owner.
                            owner = planner_task.owner_user_id
                        if owner not in {planner_task.owner_user_id, planner_task.assignee_id}:
                            restricted = True
                        elif related_count == 1:
                            attach_to = planner_canonical.id
                            owner = planner_task.owner_user_id
                        else:
                            execution_for = planner_canonical.id
                            owner = owner or planner_task.owner_user_id
            elif owner is None:
                reason = "owner_unproven"
            # _locked_batch already selected and refreshed the schedule FOR UPDATE.
            source_ids = await _source_ids(session, schedule, reference, lock=True)
            task = None
            if reason is None:
                task = await compatibility_writer._write_agent(
                    session,
                    row,
                    reference,
                    mapping,
                    source_ids,
                    owner_user_id=owner,
                    attach_to_task_id=attach_to,
                    execution_for_task_id=execution_for,
                )
                if (
                    restricted
                    and task is not None
                    and planner_canonical is not None
                    and task.id != planner_canonical.id
                ):
                    await compatibility_writer.link(
                        session,
                        tenant_id=row.tenant_id,
                        from_task_id=task.id,
                        relation="related",
                        to_task_id=planner_canonical.id,
                        legacy_id=row.id,
                        details={"restricted": True, "reason": "visibility_boundary"},
                    )
            else:
                await compatibility_writer._alias_unresolved(
                    session,
                    row=row,
                    mapping=mapping,
                    source_ids=source_ids,
                    reason=reason,
                    details={"source_table": "agent_tasks", "planner_id": planner_id},
                )
            record_owner = task.owner_user_id if task is not None else owner
            outcome = (
                "unresolved" if task is None else "restricted" if restricted else "replayed" if replay else "mapped"
            )
            if not replay and task is not None and row.updated_at > run.watermark and not restricted:
                outcome = "replayed"
            await self._record(
                session,
                run,
                namespace=AGENT_NAMESPACE,
                legacy_id=row.id,
                task_id=None if task is None else task.id,
                outcome=outcome,
                source_fingerprint=_agent_fingerprint(row),
                access_fingerprint=_agent_access_fingerprint(row, record_owner, source_ids),
                reason=reason,
                details={
                    "planner_id": planner_id,
                    "attached": task is not None and planner_canonical is not None and task.id == planner_canonical.id,
                    "execution_for": (
                        execution_for
                        if task is not None and planner_canonical is not None and task.id != planner_canonical.id
                        else None
                    ),
                    "restricted": restricted,
                    "source_ids": source_ids,
                },
            )
            setattr(run, cursor_name, row.id)
            if not replay:
                self._count(run, "agent")
            self._count(run, outcome)
        return len(rows)

    async def _record(self, session, run, **values):
        namespace = values.pop("namespace")
        existing = await session.scalar(
            select(TaskBackfillRecord).where(
                TaskBackfillRecord.tenant_id == run.tenant_id,
                TaskBackfillRecord.run_id == run.id,
                TaskBackfillRecord.legacy_namespace == namespace,
                TaskBackfillRecord.legacy_id == values["legacy_id"],
            )
        )
        if existing is None:
            session.add(
                TaskBackfillRecord(
                    tenant_id=run.tenant_id,
                    run_id=run.id,
                    legacy_namespace=namespace,
                    legacy_id=values.pop("legacy_id"),
                    **values,
                )
            )
        else:
            for key, value in values.items():
                setattr(existing, key, value)
        await session.flush()

    @staticmethod
    def _count(run, key: str):
        counts = dict(run.counts or {})
        counts[key] = int(counts.get(key, 0)) + 1
        run.counts = counts


legacy_backfill_service = LegacyBackfillService()
