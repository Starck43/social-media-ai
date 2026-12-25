"""Shared schedule availability for readers and admission during T101."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


# T101: creation and delivery are suspended until both replacement writers
# are ready. Existing stops and read-only receipt checks remain available.
PAUSED_DELIVERY_JOBS = frozenset({"digest.subscription", "social.brief", "social.brief.native"})


def delivery_paused(job_type: str | None) -> bool:
    return job_type in PAUSED_DELIVERY_JOBS


class ScheduleRetired(PermissionError):
    """An obsolete schedule reference cannot authorize execution."""


async def legacy_schedules_available(session: AsyncSession, *, allow_parked: bool = True) -> bool:
    """Only a verified contraction may omit legacy history and transport checks."""
    from app.tasks.maintenance import check_guards

    return await check_guards(session, allow_parked=allow_parked)


async def require_schedule_storage(session: AsyncSession, *, allow_parked: bool = True) -> None:
    """An empty lookup could authorize fallback work against unrelated sources."""
    if not await legacy_schedules_available(session, allow_parked=allow_parked):
        raise ScheduleRetired("retired_schedule_reference")


async def require_retired_storage(session: AsyncSession, *, allow_parked: bool = False) -> None:
    """Refuse a mixed build before omitting an old owner, quota or execution dependency."""
    if await legacy_schedules_available(session, allow_parked=allow_parked):
        raise RuntimeError("Schedule retirement required before starting canonical writers")
