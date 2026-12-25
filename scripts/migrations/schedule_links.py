"""Admission and source links for existing schedules in the caller's transaction."""

from __future__ import annotations

from contextlib import nullcontext

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session_maker
from app.core.permissions import require_permission
from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
from app.models.managers.job_manager import JobManager
from app.services.collection.source_deletion import valid_source_row_id
from app.types import ActionType
from scripts.migrations.schedule_archive import schedule_link_table, schedule_model, schedule_source_evidence


def schedule_workspace(task_id: int, tenant_id: int | None = None) -> int:
    """An operator grant cannot replace an explicit workspace selection."""
    if not valid_source_row_id(task_id):
        raise ValueError("Invalid task ID")
    selected = current_tenant_id()
    if (
        is_bypass()
        or not valid_source_row_id(selected)
        or (tenant_id is not None and (not valid_source_row_id(tenant_id) or tenant_id != selected))
    ):
        raise TenantContextError("Schedule sources require the owning workspace")
    return selected


async def _lock_schedule_row(session, schedule, tenant_id: int, task_id: int):
    return await session.scalar(
        select(schedule)
        .where(schedule.id == task_id, schedule.tenant_id == tenant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def lock_schedule_for_mutation(session: AsyncSession, task_id: int, *, tenant_id: int | None = None):
    """Lock in admission order and refresh the schedule before checking transfer."""
    tenant_id = schedule_workspace(task_id, tenant_id)
    schedule = await schedule_model(session)
    await JobManager.lock_source_admission(session, tenant_id)
    row = await _lock_schedule_row(session, schedule, tenant_id, task_id)
    if row is not None:
        from scripts.migrations.schedule_transfer import compatibility_writer

        await compatibility_writer.require_agent_writer(session, row)
    return row


async def lock_source_owner(session: AsyncSession, task_id: int, *, tenant_id: int | None = None):
    """Maintenance aliases cannot acquire a source, even before the first link."""
    from app.models.scheduling.maintenance import MaintenanceSchedule
    from app.tasks.maintenance import has_maintenance_schedules

    task = await lock_schedule_for_mutation(session, task_id, tenant_id=tenant_id)
    if task is not None and await has_maintenance_schedules(session):
        if await session.scalar(
            select(MaintenanceSchedule.legacy_id).where(
                MaintenanceSchedule.tenant_id == task.tenant_id, MaintenanceSchedule.legacy_id == task_id
            )
        ):
            raise ValueError("A maintenance schedule cannot own or link sources")
    return task


async def lock_link_sources(db: AsyncSession, task, values: list[int]) -> None:
    """Read current custody in ID order under the workspace and schedule locks."""
    from app.models.collection.source import Source

    sources = (
        await db.execute(
            select(Source.id, Source.owner_task_id, Source.lane_private)
            .where(Source.tenant_id == task.tenant_id, Source.id.in_(values))
            .order_by(Source.id)
            .with_for_update()
        )
    ).all()
    if {source.id for source in sources} != set(values):
        raise ValueError("Task sources must belong to the same workspace")
    if any(
        (source.owner_task_id is not None or source.lane_private) and source.owner_task_id != task.id
        for source in sources
    ):
        raise ValueError("A task-owned source cannot be linked to another task")


async def select_schedule_sources(session: AsyncSession, task_id: int, *, refresh=None) -> list[int] | None:
    """Use a separate statement after a lock wait so newly committed links are visible."""
    tenant_id = schedule_workspace(task_id)
    schedule = await schedule_model(session)
    if refresh is not None:
        current = await _lock_schedule_row(session, schedule, tenant_id, task_id)
        if current is not refresh:
            from app.services.planner.legacy_migration import LegacyMappingConflict

            raise LegacyMappingConflict("schedule_unavailable")
    return await schedule_source_evidence(session, schedule, tenant_id, task_id, locked_row=refresh)


def _linked_ids(ids: list[int] | None) -> list[int]:
    if ids is None:
        raise ValueError("A linked source is unavailable to this task")
    return ids


async def get_schedule_sources(task_id: int, *, session: AsyncSession | None = None) -> list[int]:
    async with nullcontext(session) if session is not None else async_session_maker() as db:
        return _linked_ids(await select_schedule_sources(db, task_id))


@require_permission("agenttask", ActionType.UPDATE)
async def add_schedule_sources(task_id: int, source_ids: list[int], session: AsyncSession | None = None) -> int:
    """Add links once, preserving the transaction and revalidating every sibling."""
    schedule_workspace(task_id)
    values = set()
    for source_id in source_ids:
        if not valid_source_row_id(source_id):
            raise ValueError("Invalid source IDs")
        values.add(source_id)
    if not values:
        return 0
    async with nullcontext(session) if session is not None else async_session_maker.begin() as db:
        task = await lock_source_owner(db, task_id)
        if task is None:
            return 0
        schedule = type(task)
        existing = _linked_ids(await schedule_source_evidence(db, schedule, task.tenant_id, task_id))
        await lock_link_sources(db, task, sorted(values.union(existing)))
        added = sorted(values.difference(existing))
        if added:
            from scripts.migrations.schedule_transfer import compatibility_writer

            await JobManager().delete_pending_for_task(db, tenant_id=task.tenant_id, task_id=task_id)
            await db.execute(
                insert(schedule_link_table(schedule))
                .values([{"agent_task_id": task_id, "source_id": source_id} for source_id in added])
                .on_conflict_do_nothing()
            )
            await compatibility_writer.refresh_agent(db, task)
        return len(values)
