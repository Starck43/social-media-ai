"""Workspace-specific access to the deployment Yandex key. Never store secrets here."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from .yandex import YandexSettings

PROVIDER = "search_yandex_policy"


class SearchPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    access: Literal["disabled", "superuser", "workspace"] = "disabled"
    daily_limit: int = Field(default=0, ge=0, le=100000)

    def allows(self, superuser: bool) -> bool:
        return self.daily_limit > 0 and (self.access == "workspace" or self.access == "superuser" and superuser)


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
    if not settings.folder_id.strip() or not settings.api_key.get_secret_value().strip():
        return 0
    policy = await policy_for(session, tenant_id, settings)
    return policy.daily_limit if policy.allows(await is_superuser(session, actor_id)) else 0
