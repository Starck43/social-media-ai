"""Shared schedule availability for readers and admission during T101."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class ScheduleRetired(PermissionError):
    """An obsolete schedule reference cannot authorize execution."""


async def legacy_schedules_available(session: AsyncSession) -> bool:
    """Only the verified isolated cutover can omit legacy history and transport checks."""
    from app.core.config import settings

    if settings.DB_SCHEMA != "t12_drill":
        return True
    from app.tasks.maintenance import check_guards

    return await check_guards(session)


async def require_schedule_storage(session: AsyncSession) -> None:
    """An empty lookup could authorize fallback work against unrelated sources."""
    if not await legacy_schedules_available(session):
        raise ScheduleRetired("retired_schedule_reference")
