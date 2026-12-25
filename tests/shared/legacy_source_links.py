"""Historical schedule links and replace-all transactions for comparison tests only."""

from __future__ import annotations

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import require_permission
from app.models.managers.job_manager import JobManager
from app.models.scheduling.agent_task import agent_task_sources
from app.services.collection.schedule_sources import get_schedule_sources, lock_link_sources, lock_source_owner
from app.services.planner.legacy_migration import compatibility_writer
from app.types import ActionType
from tests.shared.legacy_schedules import LegacySchedules


async def seed_source_links(session: AsyncSession, task_id: int, source_ids: list[int]) -> None:
    """Seed already issued links in the fixture transaction without a live admission or refresh."""
    if source_ids:
        await session.execute(
            agent_task_sources.insert(),
            [{"agent_task_id": task_id, "source_id": source_id} for source_id in source_ids],
        )


class LegacySourceLinks(LegacySchedules):
    @require_permission("agenttask", ActionType.UPDATE)
    async def set_sources(self, task_id: int, source_ids: list[int], session: AsyncSession | None = None) -> int:
        if type(task_id) is not int or task_id <= 0:
            raise ValueError("Invalid task ID")
        if any(type(value) is not int or value <= 0 for value in source_ids):
            raise ValueError("Invalid source IDs")
        values = sorted(set(source_ids))
        async with self._get_owned_session(session) as db:
            task = await lock_source_owner(db, task_id)
            if task is None:
                return 0
            if values:
                await lock_link_sources(db, task, values)
            if values != await get_schedule_sources(task_id, session=db):
                await JobManager().delete_pending_for_task(db, tenant_id=task.tenant_id, task_id=task_id)
                await db.execute(delete(agent_task_sources).where(agent_task_sources.c.agent_task_id == task_id))
                await seed_source_links(db, task_id, values)
                await compatibility_writer.refresh_agent(db, task)
            return len(values)
