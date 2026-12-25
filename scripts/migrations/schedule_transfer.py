"""Historical writer for the explicit offline backfill and reversal only."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models.managers.job_manager import valid_job_key
from app.models.planner import LegacyTaskId, Task
from app.models.planner.legacy import AGENT_NAMESPACE
from app.services.planner.legacy_identity import LegacyIdentityError, LegacyReference
from app.services.planner.legacy_migration import (
    LegacyCompatibilityWriter,
    LegacyMappingConflict,
    _agent_access_fingerprint,
    _agent_fingerprint,
    _timestamp,
)
from scripts.migrations.schedule_links import select_schedule_sources


def _require_agent_workspace(tenant_id: int) -> None:
    # Offline backfill can name its workspace explicitly, but cannot override a selection.
    selected = current_tenant_id()
    if (
        is_bypass()
        or not valid_job_key(tenant_id)
        or (selected is not None and (not valid_job_key(selected) or selected != tenant_id))
    ):
        raise LegacyIdentityError("invalid_workspace")


def _agent_reference(row: Any) -> LegacyReference:
    _require_agent_workspace(row.tenant_id)
    if not valid_job_key(row.id):
        raise LegacyIdentityError("invalid_legacy_id")
    return LegacyReference(row.tenant_id, AGENT_NAMESPACE, row.id)


async def _agent_source_ids(session: AsyncSession, row: Any, *, for_write: bool = False) -> list[int]:
    reference = _agent_reference(row)
    # Offline callers can supply a workspace only after the reference has
    # ruled out bypass and a conflicting selection.
    with tenant_scope(reference.tenant_id):
        ids = await select_schedule_sources(session, reference.legacy_id, refresh=row if for_write else None)
    if ids is None:
        raise LegacyMappingConflict("schedule_source_unavailable")
    return ids


class ScheduleTransfer(LegacyCompatibilityWriter):
    async def require_agent_writer(self, session: AsyncSession, row: Any) -> None:
        """After the workspace and schedule locks, before any caller-owned mutation."""
        if self._database_session(session):
            await self._mapping(session, _agent_reference(row))

    async def _sync_agent_mirror(
        self,
        session: AsyncSession,
        row: Any,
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

    async def refresh_agent(self, session: AsyncSession, row: Any) -> Task | None:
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


compatibility_writer = ScheduleTransfer()
