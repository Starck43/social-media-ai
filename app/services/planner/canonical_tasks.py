"""Canonical local tasks. Legacy planner entry points retain their original scope."""

from datetime import datetime, timezone
from typing import Literal

from pydantic import Field, StrictBool, StrictInt
from sqlalchemy import and_, delete, or_, select

from app.core.access_catalog import workspace_grants
from app.core.database import with_db_session
from app.core.permissions import get_current_user, has_permission
from app.models import TenantUser, User
from app.models.planner import Task, TaskParticipant
from app.schemas.business import BusinessSchema
from app.services.planner.contracts import TaskCreate, TaskOut, TaskUpdate
from app.services.planner.tasks import MANAGERS, PlannerConflict, PlannerService, PlannerUnavailable
from app.types import ActionType

Visibility = Literal["private", "shared", "workspace"]


class CreateTask(TaskCreate):
    visibility: Visibility = "private"


class UpdateTask(TaskUpdate):
    visibility: Visibility | None = None


class UpdateParticipation(BusinessSchema):
    expected_version: StrictInt = Field(gt=0)
    user_id: StrictInt = Field(gt=0)
    role: Literal["collaborator", "watcher"]
    enabled: StrictBool
    can_run: StrictBool = False
    can_edit_queries: StrictBool = False


class CanonicalTaskOut(TaskOut):
    visibility: Visibility
    paused_at: datetime | None = None
    paused_by_user_id: int | None = None
    pause_comment: str = ""


class Completion(BusinessSchema):
    task: CanonicalTaskOut
    next_task: CanonicalTaskOut | None = None


def _collaborates(user_id):
    return (
        select(TaskParticipant.user_id)
        .where(
            TaskParticipant.tenant_id == Task.tenant_id,
            TaskParticipant.task_id == Task.id,
            TaskParticipant.user_id == user_id,
            TaskParticipant.role == "collaborator",
        )
        .exists()
    )


def _mine(user_id):
    return or_(
        Task.owner_user_id == user_id,
        Task.assignee_id == user_id,
        and_(Task.visibility != "private", _collaborates(user_id)),
    )


class CanonicalTaskService(PlannerService):
    model = Task
    create_schema = CreateTask
    complete_schema = Completion

    @staticmethod
    def project(row):
        return CanonicalTaskOut(
            **PlannerService.project(row).model_dump(),
            visibility=row.visibility,
            paused_at=getattr(row, "paused_at", None),
            paused_by_user_id=getattr(row, "paused_by_user_id", None),
            pause_comment=getattr(row, "pause_comment_encrypted", None) or "",
        )

    @staticmethod
    def visibility(actor_id, role):
        team = [Task.visibility == "workspace"]
        if role in MANAGERS:
            team.append(Task.visibility == "shared")
        return and_(Task.deleted_at.is_(None), or_(_mine(actor_id), *team))

    def filter_list(self, query, identity, view):
        if view == "mine":
            return query.where(_mine(identity[1]))
        if view == "team":
            return query.where(Task.visibility.in_(("shared", "workspace")))
        if view is not None:
            raise ValueError("invalid_task_view")
        return query

    async def project_for_actor(self, rows, session, identity, *, authoritative=False):
        tenant_id, actor_id, role = identity
        parent_ids = {row.parent_id for row in rows if row.parent_id is not None}
        visible_parents = set()
        if parent_ids:
            visible_parents = set(
                await session.scalars(
                    select(Task.id).where(
                        Task.tenant_id == tenant_id, Task.id.in_(parent_ids), self.visibility(actor_id, role)
                    )
                )
            )
        can_view_contacts = ("contact", ActionType.VIEW) in workspace_grants(role) and has_permission(
            get_current_user(), "contact", ActionType.VIEW
        )
        return [
            self.project(row).model_copy(
                update={
                    "parent_id": row.parent_id if row.parent_id in visible_parents else None,
                    "contact_id": row.contact_id if can_view_contacts else None,
                }
            )
            for row in rows
        ]

    async def check_changed_references(self, session, request, identity, row, changes):
        new_links = {field: None for field in ("assignee_id", "contact_id", "parent_id") if field not in changes}
        await self._references(session, request.model_copy(update=new_links), identity, own_id=row.id)

    @staticmethod
    def action_allowed(identity, action):
        return ("plannertask", action) in workspace_grants(identity[2]) and has_permission(
            get_current_user(), "plannertask", action
        )

    async def action_actor(self, session, action, *, member_channel=None):
        identity = await self._actor(session, action, member_channel=member_channel)
        if not self.action_allowed(identity, action):
            raise PermissionError("task_action_denied")
        return identity

    async def _task(self, session, task_id, identity, *, lock=False):
        row = await super()._task(session, task_id, identity, lock=lock)
        if lock and not await self._can_edit(session, row, identity):
            raise PermissionError("task_update_denied")
        return row

    @staticmethod
    def _can_share(row, identity):
        return row.owner_user_id == identity[1] or (row.visibility != "private" and identity[2] in MANAGERS)

    async def _can_edit(self, session, row, identity):
        # General changes can replace the model, resource scope, schedule and
        # sharing policy. Query editors use a narrower revision command.
        return self._can_share(row, identity) or row.assignee_id == identity[1]

    async def _granted(self, session, row, identity, field):
        tenant_id, user_id, _ = identity
        if row.tenant_id != tenant_id or not self.action_allowed(identity, ActionType.UPDATE):
            return False
        if row.owner_user_id == user_id:
            return True
        if row.visibility == "private":
            return False
        return bool(
            await session.scalar(
                select(field).where(
                    TaskParticipant.tenant_id == tenant_id,
                    TaskParticipant.task_id == row.id,
                    TaskParticipant.user_id == user_id,
                    TaskParticipant.role == "collaborator",
                )
            )
        )

    async def shares_results(self, session, row, identity):
        if row.tenant_id != identity[0] or row.visibility == "private" or row.owner_user_id == identity[1]:
            return False
        return bool(
            await session.scalar(
                select(TaskParticipant.user_id).where(
                    TaskParticipant.tenant_id == identity[0],
                    TaskParticipant.task_id == row.id,
                    TaskParticipant.user_id == identity[1],
                    TaskParticipant.role == "collaborator",
                )
            )
        )

    async def can_run(self, session, row, identity):
        return await self._granted(session, row, identity, TaskParticipant.can_run)

    async def can_edit_queries(self, session, row, identity):
        return await self._granted(session, row, identity, TaskParticipant.can_edit_queries)

    async def execution_task(self, session, task_id, identity, *, lock=True):
        row = await super()._task(session, task_id, identity, lock=lock)
        if not await self.can_run(session, row, identity):
            raise PermissionError("task_run_denied")
        return row

    async def query_edit_task(self, session, task_id, identity):
        row = await super()._task(session, task_id, identity, lock=True)
        if not await self.can_edit_queries(session, row, identity):
            raise PermissionError("task_query_edit_denied")
        return row

    async def check_edit_fields(self, session, row, identity, changes):
        if {"visibility", "assignee_id"} & changes.keys() and not self._can_share(row, identity):
            raise PermissionError("task_share_denied")

    async def apply_edit(self, session, row, changes):
        if changes.get("visibility") == "private":
            await session.execute(
                delete(TaskParticipant).where(
                    TaskParticipant.tenant_id == row.tenant_id,
                    TaskParticipant.task_id == row.id,
                )
            )

    async def _change(self, session, task_id, request, *, reschedule=False):
        fields_set = getattr(request, "model_fields_set", set())
        due_touched = reschedule or bool(fields_set & {"due_at", "due_date", "timezone"})
        previous_due = None
        if due_touched:
            prev_row = await session.get(Task, task_id)
            if prev_row is not None:
                previous_due = (prev_row.due_at, prev_row.due_date, prev_row.timezone)
        result = await super()._change(session, task_id, request, reschedule=reschedule)
        if not reschedule and getattr(request, "status", None) == "in_progress" and result.paused_at is not None:
            row = await session.scalar(select(Task).where(Task.id == task_id).execution_options(populate_existing=True))
            if row is not None:
                row.paused_at = None
                row.paused_by_user_id = None
                row.pause_comment_encrypted = None
                await session.flush()
                result = result.model_copy(update={"paused_at": None, "paused_by_user_id": None, "pause_comment": ""})
        if (
            due_touched
            and result.status in {"todo", "in_progress"}
            and (result.due_at is not None or result.due_date is not None)
            and (previous_due is None or (result.due_at, result.due_date, result.timezone) != previous_due)
        ):
            from app.services.communications.commitments import commitment_service

            await commitment_service.sync_reminder_for_due_change(
                session,
                task_id=task_id,
                mark_snoozed=True,
            )
        return result

    @with_db_session
    async def pause(self, task_id: int, expected_version: int, comment: str, *, pause_schedule: bool = True, session):
        """Pause an open task and all future schedule admissions, with actor attribution."""
        from app.models.planner.task_run import TaskTrigger

        clean_comment = (comment or "").strip()
        if not clean_comment or len(clean_comment) > 2000 or "\x00" in clean_comment:
            raise ValueError("invalid_pause_comment")
        identity = await self._actor(session, ActionType.UPDATE)
        row = await self._task(session, task_id, identity, lock=True)
        self._editable(row, expected_version)
        row.paused_at = datetime.now(timezone.utc)
        row.paused_by_user_id = identity[1]
        row.pause_comment_encrypted = clean_comment
        if row.status == "in_progress":
            row.status = "todo"
        trigger = await session.scalar(
            select(TaskTrigger)
            .where(TaskTrigger.tenant_id == row.tenant_id, TaskTrigger.task_id == row.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if trigger is not None:
            trigger.search_hold = None
            trigger.enabled = False
            trigger.next_due_at = None
        row.version += 1
        await session.flush()
        (result,) = await self.project_for_actor([row], session, identity)
        return result

    @with_db_session
    async def resume(self, task_id: int, expected_version: int, session):
        from app.services.task_execution_plans import execution_plan_service
        from app.services.task_run_triggers import task_trigger_service

        identity = await self._actor(session, ActionType.UPDATE, member_channel="web")
        row = await self._task(session, task_id, identity, lock=True)
        self._editable(row, expected_version)
        row.status = "in_progress"
        row.paused_at = row.paused_by_user_id = row.pause_comment_encrypted = None
        row.version += 1
        stored = await execution_plan_service._revision(session, row)
        if stored is not None:
            from app.services.task_chat import _latest_definition

            plan, _ = _latest_definition(stored)
            if plan.trigger.type == "schedule":
                await task_trigger_service.configure(
                    row.id,
                    revision=stored.revision,
                    expected_version=row.version,
                    enabled=True,
                    session=session,
                )
        await session.flush()
        (result,) = await self.project_for_actor([row], session, identity)
        return result

    @with_db_session
    async def reopen(self, task_id: int, expected_version: int, *, tz_name: str | None = None, now=None, session):
        """Reopen a non-recurring task completed on the current workspace day."""
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        from app.models import Tenant
        from app.models.planner.task_run import TaskTrigger

        identity = await self.action_actor(session, ActionType.UPDATE)
        row = await self._task(session, task_id, identity, lock=True)
        if type(expected_version) is not int or expected_version <= 0 or row.version != expected_version:
            raise PlannerConflict("stale_version")
        if row.status != "done":
            raise PlannerConflict("task_not_done")
        if row.recurrence or row.recurrence_source != "planner":
            raise PlannerConflict("recurring_task_cannot_reopen")
        has_trigger = await session.scalar(
            select(TaskTrigger.id).where(TaskTrigger.tenant_id == row.tenant_id, TaskTrigger.task_id == row.id).limit(1)
        )
        has_successor = await session.scalar(
            select(Task.id).where(Task.tenant_id == row.tenant_id, Task.previous_occurrence_id == row.id).limit(1)
        )
        if has_trigger is not None or has_successor is not None:
            raise PlannerConflict("recurring_task_cannot_reopen")

        resolved_tz = (
            tz_name
            or await session.scalar(select(Tenant.timezone).where(Tenant.id == identity[0]))
            or row.timezone
            or "UTC"
        )
        try:
            zone = ZoneInfo(resolved_tz)
        except (ZoneInfoNotFoundError, ValueError):
            zone = timezone.utc
        current = now if isinstance(now, datetime) else datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        completed = row.completed_at
        if completed is None:
            raise PlannerConflict("reopen_window_expired")
        if completed.tzinfo is None:
            completed = completed.replace(tzinfo=timezone.utc)
        if completed.astimezone(zone).date() != current.astimezone(zone).date():
            raise PlannerConflict("reopen_window_expired")

        row.status = "todo"
        row.completed_at = None
        row.version += 1
        await session.flush()
        (result,) = await self.project_for_actor([row], session, identity)
        return result

    @with_db_session
    async def reschedule(self, task_id, request, session):
        identity = await self._actor(session, ActionType.UPDATE)
        row = await self._task(session, task_id, identity, lock=True)
        if row.recurrence_source != "planner":
            raise PlannerConflict("planner_source_unavailable")
        if row.status != "done":
            return await self._change(session, task_id, request, reschedule=True)
        # Completed work permits only a new deadline. Reopening remains an explicit command.
        if row.version != request.expected_version or request.scope != "occurrence":
            raise PlannerConflict("planner_not_editable")
        values = self.project(row).model_dump(include=set(self.create_schema.model_fields))
        values.update(due_at=request.due_at, due_date=request.due_date, timezone=request.timezone)
        updated = self.create_schema.model_validate(values)
        row.due_at, row.due_date, row.timezone = updated.due_at, updated.due_date, updated.timezone
        row.version += 1
        await session.flush()
        (result,) = await self.project_for_actor([row], session, identity)
        return result

    @with_db_session
    async def set_participant(self, task_id, request: UpdateParticipation, session):
        identity = await self._actor(session, ActionType.UPDATE)
        row = await super()._task(session, task_id, identity, lock=True)
        self._editable(row, request.expected_version)
        if request.role == "collaborator" and (row.owner_user_id != identity[1] or row.visibility == "private"):
            raise PermissionError("task_share_denied")
        if request.role == "watcher" and (
            identity[1] != request.user_id or request.can_run or request.can_edit_queries
        ):
            raise PermissionError("task_watch_denied")
        if request.enabled:
            member = await session.scalar(
                select(TenantUser.id)
                .join(User, User.id == TenantUser.user_id)
                .where(
                    TenantUser.tenant_id == identity[0],
                    TenantUser.user_id == request.user_id,
                    TenantUser.is_active.is_(True),
                    User.is_active.is_(True),
                )
                .with_for_update(read=True)
            )
            if member is None:
                raise PlannerUnavailable("task_unavailable")
        key = (identity[0], task_id, request.user_id, request.role)
        existing = await session.get(TaskParticipant, key)
        if request.enabled and existing is None:
            session.add(
                TaskParticipant(
                    tenant_id=key[0],
                    task_id=key[1],
                    user_id=key[2],
                    role=key[3],
                    can_run=request.can_run,
                    can_edit_queries=request.can_edit_queries,
                )
            )
            row.version += 1
        elif request.enabled and (existing.can_run, existing.can_edit_queries) != (
            request.can_run,
            request.can_edit_queries,
        ):
            existing.can_run, existing.can_edit_queries = request.can_run, request.can_edit_queries
            row.version += 1
        elif not request.enabled and existing is not None:
            await session.delete(existing)
            row.version += 1
        await session.flush()
        (result,) = await self.project_for_actor([row], session, identity)
        return result

    async def successor_template(self, session, template, identity):
        tenant_id = identity[0]
        changes = {}
        if template.assignee_id is not None:
            if await self._active_assignee(session, tenant_id, template.assignee_id) is None:
                changes["assignee_id"] = None
        if template.contact_id is not None:
            if await self._active_contact(session, tenant_id, template.contact_id) is None:
                changes["contact_id"] = None
        if template.parent_id is not None:
            parent = await session.scalar(
                select(Task.id)
                .where(Task.tenant_id == tenant_id, Task.id == template.parent_id, Task.deleted_at.is_(None))
                .with_for_update(read=True)
            )
            if parent is None:
                changes["parent_id"] = None
        # The series already admitted these links. The completer does not
        # gain the authority to set new ones or to view their targets.
        return template.model_copy(update=changes) if changes else template

    async def copy_occurrence_participants(self, session, row, successor):
        if successor.visibility == "private":
            return
        participants = await session.execute(
            select(TaskParticipant.user_id, TaskParticipant.role)
            .join(
                TenantUser,
                and_(TenantUser.tenant_id == row.tenant_id, TenantUser.user_id == TaskParticipant.user_id),
            )
            .join(User, User.id == TenantUser.user_id)
            .where(
                TaskParticipant.tenant_id == row.tenant_id,
                TaskParticipant.task_id == row.id,
                TenantUser.is_active.is_(True),
                User.is_active.is_(True),
            )
        )
        for user_id, role in participants:
            session.add(TaskParticipant(tenant_id=row.tenant_id, task_id=successor.id, user_id=user_id, role=role))

    async def visible_successor(self, session, identity, successor):
        try:
            return await self._task(session, successor.id, identity)
        except PlannerUnavailable:
            return None

    async def delete(self, task_id, expected_version, session=None):
        """Canonical deletion is owned by the confirmed command in P22-T05."""
        raise PermissionError("confirmed_task_delete_required")


task_service = CanonicalTaskService()
