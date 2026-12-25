"""Historical schedule removal for rollback comparisons and fixture teardown only."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, update

from app.core.permissions import require_permission
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models.managers.job_manager import JobManager, valid_job_key
from app.models.planner import Task
from app.services.planner.legacy_migration import AGENT_NAMESPACE, LegacyMappingConflict, _validate_reference
from app.tasks.schedule_storage import require_schedule_storage
from app.types import ActionType
from scripts.migrations.schedule_transfer import compatibility_writer
from tests.shared.legacy_schedules import LegacySchedules

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from scripts.migrations.agent_task import AgentTask


async def _tombstone_legacy_alias(session: AsyncSession, row: AgentTask) -> None:
    """Reproduce the pre-retirement mirror write under the caller's schedule lock."""
    if not compatibility_writer._database_session(session):
        return
    reference = _validate_reference(row.tenant_id, AGENT_NAMESPACE, row.id)
    mapping = await compatibility_writer._mapping(session, reference)
    if mapping is None or mapping.task_id is None:
        return
    details = dict(mapping.details or {})
    details["deleted"] = True
    if details.get("attached"):
        mapping.task_id = None
        mapping.resolution = "unresolved"
    else:
        task = await session.scalar(
            select(Task).where(Task.tenant_id == row.tenant_id, Task.id == mapping.task_id).with_for_update()
        )
        if task is None:
            raise LegacyMappingConflict("canonical_task_missing")
        task.deleted_at = datetime.now(timezone.utc)
    mapping.details = details
    mapping.resolution_reason = "legacy_deleted"
    await session.flush()


async def _delete_locked(session: AsyncSession, task: AgentTask) -> None:
    from app.models import Source

    # Do not leave a detached queued run or expose an orphan lane to all-active collection.
    await JobManager().delete_pending_for_task(session, tenant_id=task.tenant_id, task_id=task.id)
    await _tombstone_legacy_alias(session, task)
    await session.execute(
        update(Source)
        .where(Source.tenant_id == task.tenant_id, Source.owner_task_id == task.id)
        .values(owner_task_id=None, is_active=False)
    )
    await session.delete(task)


@require_permission("agenttask", ActionType.DELETE)
async def delete_legacy_schedule(instance_id: int, *, session: AsyncSession | None = None) -> bool:
    manager = LegacySchedules()
    async with manager._get_owned_session(session) as db:
        scope = nullcontext()
        if is_bypass() and current_tenant_id() is None:
            # A trusted fixture operator may span workspaces. Resolve only the
            # issued tenant here and recheck both IDs under normal admission.
            if not valid_job_key(instance_id):
                raise ValueError("Invalid task ID")
            await require_schedule_storage(db)
            tenant_id = await db.scalar(select(manager.model.tenant_id).where(manager.model.id == instance_id))
            if tenant_id is None:
                return False
            scope = tenant_scope(tenant_id)
        with scope:
            current = await manager._lock_task_for_mutation(db, instance_id)
            if current is None:
                return False
            manager._require_job_retention_permission(current.job_type)
            await _delete_locked(db, current)
            await db.flush()
            return True


def _locked_workspace(task: AgentTask):
    """After a trusted cross-workspace scan, validate each locked row in its own workspace."""
    if is_bypass() and current_tenant_id() is None:
        return tenant_scope(task.tenant_id)
    return nullcontext()


@require_permission("agenttask", ActionType.DELETE)
async def delete_legacy_schedules(session: AsyncSession | None = None, **filters: Any) -> int:
    from scripts.migrations.agent_task import AgentTask

    manager = LegacySchedules()
    async with manager._get_owned_session(session) as db:
        await require_schedule_storage(db)
        query = manager.get_queryset(db).filter(**filters)
        matching = list(await query.all())
        if not matching:
            return 0
        for tenant_id in sorted({row.tenant_id for row in matching}):
            await JobManager.lock_source_admission(db, tenant_id)
        # Restrict the second read to the original candidates and repeat the scoped filters.
        locked = list(
            await db.scalars(
                query.filter(AgentTask.id.in_([row.id for row in matching]))
                .to_select()
                .order_by(AgentTask.tenant_id, AgentTask.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        for task in locked:
            with _locked_workspace(task):
                manager._require_job_retention_permission(task.job_type)
                await compatibility_writer.require_agent_writer(db, task)
        for task in locked:
            with _locked_workspace(task):
                await _delete_locked(db, task)
        await db.flush()
        return len(locked)
