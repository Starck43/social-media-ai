"""Historical schedule removal for rollback comparisons and fixture teardown only."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import update

from app.core.permissions import require_permission
from app.models.managers.agent_task_manager import AgentTaskManager
from app.models.managers.job_manager import JobManager
from app.services.planner.legacy_migration import compatibility_writer
from app.tasks.schedule_storage import require_schedule_storage
from app.types import ActionType

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.scheduling.agent_task import AgentTask


async def _delete_locked(session: AsyncSession, task: AgentTask) -> None:
    from app.models import Source

    # Do not leave a detached queued run or expose an orphan lane to all-active collection.
    await JobManager().delete_pending_for_task(session, tenant_id=task.tenant_id, task_id=task.id)
    await compatibility_writer.delete_agent(session, task)
    await session.execute(
        update(Source)
        .where(Source.tenant_id == task.tenant_id, Source.owner_task_id == task.id)
        .values(owner_task_id=None, is_active=False)
    )
    await session.delete(task)


@require_permission("agenttask", ActionType.DELETE)
async def delete_legacy_schedule(instance_id: int, *, session: AsyncSession | None = None) -> bool:
    manager = AgentTaskManager()
    async with manager._get_owned_session(session) as db:
        current = await manager._lock_task_for_mutation(db, instance_id)
        if current is None:
            return False
        manager._require_job_retention_permission(current.job_type)
        await _delete_locked(db, current)
        await db.flush()
        return True


@require_permission("agenttask", ActionType.DELETE)
async def delete_legacy_schedules(session: AsyncSession | None = None, **filters: Any) -> int:
    from app.models.scheduling.agent_task import AgentTask

    manager = AgentTaskManager()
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
            manager._require_job_retention_permission(task.job_type)
            await compatibility_writer.require_agent_writer(db, task)
        for task in locked:
            await _delete_locked(db, task)
        await db.flush()
        return len(locked)
