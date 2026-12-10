"""Workspace overrides for stored analysis and raw publication retention."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, or_, select

from app.core.database import async_session_maker
from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
from app.models import AIAnalytics, BotAction, CollectedItem, Tenant


def retention_days(value: str) -> int | None:
    """An empty setting inherits server policy; explicit windows are bounded days."""
    if not value.strip():
        return None
    if not value.strip().isascii() or not value.strip().isdigit():
        raise ValueError("invalid_retention_days")
    days = int(value)
    if not 1 <= days <= 3650:
        raise ValueError("invalid_retention_days")
    return days


async def prune_result_overrides(*, tenant_id: int | None = None, now: datetime | None = None) -> dict[str, int]:
    """Apply only explicitly enabled policies; never activate legacy rollout by default.

    This is also called by ordinary prune jobs so their server defaults cannot
    shorten a workspace override. Bot-action evidence remains protected.
    Raw text embedded in a retained analysis belongs to that analysis's lifetime.
    """
    if not is_bypass():
        scoped_id = current_tenant_id()
        if type(scoped_id) is not int or scoped_id <= 0 or tenant_id not in (None, scoped_id):
            raise TenantContextError("Result retention requires a matching tenant or explicit bypass")
        tenant_id = scoped_id
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("retention_time_must_be_aware")
    counts = {"analytics_deleted": 0, "raw_deleted": 0}
    async with async_session_maker() as session, session.begin():
        query = select(Tenant).where(
            Tenant.is_active.is_(True),
            or_(Tenant.analysis_retention_days.is_not(None), Tenant.raw_retention_days.is_not(None)),
        )
        if tenant_id is not None:
            query = query.where(Tenant.id == tenant_id)
        tenants = list(await session.scalars(query))
        for tenant in tenants:
            if tenant.analysis_retention_days is not None:
                protected = select(BotAction.id).where(BotAction.analytics_id == AIAnalytics.id).exists()
                deleted = await session.execute(
                    delete(AIAnalytics).where(
                        AIAnalytics.tenant_id == tenant.id,
                        AIAnalytics.updated_at < now - timedelta(days=tenant.analysis_retention_days),
                        ~protected,
                    )
                )
                counts["analytics_deleted"] += deleted.rowcount
            if tenant.raw_retention_days is not None:
                deleted = await session.execute(
                    delete(CollectedItem).where(
                        CollectedItem.tenant_id == tenant.id,
                        CollectedItem.created_at < now - timedelta(days=tenant.raw_retention_days),
                    )
                )
                counts["raw_deleted"] += deleted.rowcount
    return counts
