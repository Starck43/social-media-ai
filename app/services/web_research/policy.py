"""Workspace-specific access to the deployment Yandex key. Never store secrets here."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .contracts import WebResearchRefusal
from .yandex import YandexSettings

PROVIDER = "search_yandex_policy"
YANDEX_ACCOUNT_KEY = "yandex-search-v2"


class YandexUsage(TypedDict):
    """Workspace attempts. Future per-request pricing is independent of AI credits."""

    used: int | None
    limit: int
    reset_at: datetime
    unit: Literal["request"]
    price: Decimal | None


class SearchPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    access: Literal["disabled", "superuser", "workspace"] = "disabled"
    daily_limit: int = Field(default=0, ge=0, le=100000)

    def allows(self, superuser: bool) -> bool:
        return self.daily_limit > 0 and (self.access == "workspace" or self.access == "superuser" and superuser)


def credentials_available(settings: YandexSettings) -> bool:
    return bool(settings.folder_id.strip() and settings.api_key.get_secret_value().strip())


async def is_superuser(session, actor_id):
    from app.models import PlatformRole, User

    return bool(
        await session.scalar(
            select(User.id)
            .join(PlatformRole, User.role_id == PlatformRole.id)
            .where(User.id == actor_id, User.is_active.is_(True), PlatformRole.codename == "superuser")
        )
    )


async def policy_row(session, tenant_id, *, lock=False):
    from app.models import WorkspaceConnection as Connection

    q = select(Connection).where(Connection.tenant_id == tenant_id, Connection.provider_id == PROVIDER)
    if lock:
        q = q.with_for_update()
    return (await session.execute(q.execution_options(populate_existing=True))).scalar_one_or_none()


async def policy_for(session, tenant_id, settings: YandexSettings):
    row = await policy_row(session, tenant_id)
    if row is None:
        if settings.enabled and settings.tenant_id == tenant_id:
            return SearchPolicy(access="superuser", daily_limit=settings.daily_limit)
        return SearchPolicy()
    if not row.is_active or row.state != "verified" or not await is_superuser(session, row.owner_user_id):
        return SearchPolicy()
    return SearchPolicy.model_validate(row.config)


async def allowed_limit(session, tenant_id, actor_id, settings):
    if not credentials_available(settings):
        return 0
    policy = await policy_for(session, tenant_id, settings)
    superuser = policy.access == "superuser" and await is_superuser(session, actor_id)
    return policy.daily_limit if policy.allows(superuser) else 0


async def yandex_usage(session: AsyncSession, tenant_id: int, actor_id: int) -> YandexUsage | None:
    """Read the same UTC day as admission without creating, resetting or refilling a bucket."""
    from app.core.tenant_context import current_tenant_id

    from .models import WebResearchQuota
    from .service import _authorize_actor_in_db, web_research_service

    settings = web_research_service.deployment
    if (
        settings is None
        or not credentials_available(settings)
        or current_tenant_id() != tenant_id
        or type(actor_id) is not int
    ):
        return None
    with session.no_autoflush:
        try:
            _, current_actor, *_ = await _authorize_actor_in_db(session, tenant_id, lock=False)
            if actor_id != current_actor:
                return None
            limit = await allowed_limit(session, tenant_id, actor_id, settings)
            if not limit:
                return None
            now = (await session.scalar(select(func.clock_timestamp()))).astimezone(timezone.utc)
        except (WebResearchRefusal, ValidationError, SQLAlchemyError):
            return None
        try:
            used = await session.scalar(
                select(WebResearchQuota.daily_used).where(
                    WebResearchQuota.tenant_id == tenant_id,
                    WebResearchQuota.account_key == YANDEX_ACCOUNT_KEY,
                    WebResearchQuota.day_key == now.date().isoformat(),
                )
            )
            if used is None:
                used = 0
        except SQLAlchemyError:
            used = None
    return YandexUsage(
        used=used,
        limit=limit,
        reset_at=now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1),
        unit="request",
        price=None,
    )
