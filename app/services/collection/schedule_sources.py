"""Admission and source links for existing schedules in the caller's transaction."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import require_permission
from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
from app.services.collection.source_deletion import valid_source_row_id
from app.tasks.schedule_storage import ScheduleRetired
from app.types import ActionType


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


async def lock_schedule_for_mutation(session: AsyncSession, task_id: int, *, tenant_id: int | None = None):
    schedule_workspace(task_id, tenant_id)
    raise ScheduleRetired("retired_schedule_reference")


lock_source_owner = lock_schedule_for_mutation


async def select_schedule_sources(session: AsyncSession, task_id: int, *, refresh=None):
    schedule_workspace(task_id)
    raise ScheduleRetired("retired_schedule_reference")


async def get_schedule_sources(task_id: int, *, session: AsyncSession | None = None) -> list[int]:
    schedule_workspace(task_id)
    raise ScheduleRetired("retired_schedule_reference")


@require_permission("agenttask", ActionType.UPDATE)
async def add_schedule_sources(task_id: int, source_ids: list[int], session: AsyncSession | None = None) -> int:
    schedule_workspace(task_id)
    raise ScheduleRetired("retired_schedule_reference")
