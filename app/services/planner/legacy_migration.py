"""Planner compatibility writes and refresh of existing schedule mirrors."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import inspect, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant_context import current_tenant_id, is_bypass
from app.models.managers.job_manager import JobManager, valid_job_key
from app.models.planner import (
    LegacyTaskId,
    PlannerTask,
    Task,
)
from app.models.planner.legacy import AGENT_NAMESPACE, PLANNER_NAMESPACE
from app.services.collection.source_deletion import schedule_source_evidence
from app.services.planner import legacy_fingerprint, legacy_identity
from app.services.planner.legacy_identity import (
    LegacyIdentityError,
    LegacyReference,
    _validate_reference,
)
from app.tasks.schedule_storage import ScheduleRetired, require_schedule_storage

if TYPE_CHECKING:
    from app.models.scheduling import AgentTask

# Preserve historical imports for migration scripts and compatibility callers.
_json_default = legacy_fingerprint._json_default
fingerprint = legacy_fingerprint.fingerprint
project_legacy_task = legacy_identity.project_legacy_task
resolve_legacy_task = legacy_identity.resolve_legacy_task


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
    ids = await schedule_source_evidence(session, schedule, reference.tenant_id, reference.legacy_id, lock=lock)
    if ids is None:
        raise LegacyMappingConflict("schedule_source_unavailable")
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


class LegacyCompatibilityWriter:
    """Mirror planner writes and refresh existing schedules in the caller's transaction."""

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
        if lock and reference.namespace == AGENT_NAMESPACE and mapping is not None:
            if mapping.details is not None and not isinstance(mapping.details, dict):
                raise LegacyMappingConflict("canonical_task_missing")
            if (mapping.details or {}).get("execution_owner") == "task_trigger":
                raise LegacyExecutionTransferred(reference.legacy_id)
        return mapping

    async def require_agent_writer(self, session: AsyncSession, row: AgentTask) -> None:
        """After the workspace and schedule locks, before any caller-owned mutation."""
        if self._database_session(session):
            await self._mapping(session, _agent_reference(row))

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
        source_updated_at = await self._source_updated_at(session, row)
        mapping = await self._mapping(session, reference)
        if mapping is not None and mapping.task_id is not None and mapping.task_id != task.id:
            raise LegacyMappingConflict("legacy_identity_already_mapped")
        if mapping is None:
            mapping = LegacyTaskId(tenant_id=row.tenant_id, legacy_namespace=PLANNER_NAMESPACE, legacy_id=row.id)
            session.add(mapping)
        mapping.task_id = task.id
        mapping.source_fingerprint = _planner_fingerprint(row)
        mapping.access_fingerprint = _planner_access_fingerprint(row)
        mapping.source_updated_at = source_updated_at
        mapping.resolution = "mapped"
        mapping.resolution_reason = None
        mapping.details = {"source_table": "planner_tasks"}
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

    async def _sync_agent_mirror(
        self,
        session: AsyncSession,
        row: AgentTask,
        task: Task,
        mapping: LegacyTaskId,
        source_ids: list[int],
        *,
        attached: bool,
    ) -> None:
        """Update already selected objects without assigning an identity or a relationship."""
        # Standalone schedules start their own series, including mirrors created before T12.
        if not attached and task.series_id is None:
            task.series_id = task.id
        if not attached and task.title_encrypted != row.name:
            task.title_encrypted = row.name
            task.version += 1
        mapping.details = {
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
        mapping.source_fingerprint = _agent_fingerprint(row)
        mapping.access_fingerprint = _agent_access_fingerprint(row, task.owner_user_id, source_ids)
        mapping.source_updated_at = await self._source_updated_at(session, row)
        await session.flush()

    async def refresh_agent(self, session: AsyncSession, row: AgentTask) -> Task | None:
        """Refresh an existing alias after a legacy schedule or receipt write."""

        if not self._database_session(session):
            return None

        source_ids = await _agent_source_ids(session, row, for_write=True)
        reference = _agent_reference(row)
        mapping = await self._mapping(session, reference)
        if mapping is None or mapping.task_id is None:
            return None
        attached = (mapping.details or {}).get("attached", False)
        if type(attached) is not bool:
            raise LegacyMappingConflict("canonical_task_missing")
        # The schedule, sources and scoped alias are locked. Lock only its
        # readable target before deciding whether the standalone title changed.
        task = await session.scalar(
            self._mirror_query(row.tenant_id, mapping.task_id)
            .join(LegacyTaskId, (LegacyTaskId.tenant_id == Task.tenant_id) & (LegacyTaskId.task_id == Task.id))
            .where(LegacyTaskId.id == mapping.id, LegacyTaskId.readable_mapping(), Task.deleted_at.is_(None))
            .with_for_update(of=Task)
        )
        if task is None:
            raise LegacyMappingConflict("canonical_task_missing")
        await self._sync_agent_mirror(session, row, task, mapping, source_ids, attached=attached)
        return task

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


compatibility_writer = LegacyCompatibilityWriter()
