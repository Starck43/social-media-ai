"""Additional global service restrictions. Workspace/plan checks still apply."""

from sqlalchemy import select

from app.integrations.catalog import PROVIDERS
from app.models import ConnectorProvider, PlatformRole, User

ALIASES = {"gmail_api": "gmail", "1c": "onec", "jira": "jira_cloud"}


async def hidden_providers(session, actor_id: int) -> frozenset[str]:
    """Read the current role and service policy in one snapshot, denying absent catalog rows."""
    owner = (
        select(User.id)
        .join(PlatformRole, User.role_id == PlatformRole.id)
        .where(User.id == actor_id, User.is_active.is_(True), PlatformRole.codename == "superuser")
        .exists()
    )
    allowed = await session.scalars(
        select(ConnectorProvider.provider_id).where(ConnectorProvider.superuser_only.is_(False) | owner)
    )
    hidden = set(PROVIDERS).difference(allowed)
    hidden.update(alias for alias, key in ALIASES.items() if key in hidden)
    return frozenset(hidden)


async def provider_allowed(session, actor_id: int, provider_id: str) -> bool:
    return provider_id not in await hidden_providers(session, actor_id)


async def hidden_for_user(user) -> frozenset[str]:
    from app.core.database import async_session_maker

    if not getattr(user, "is_active", False):
        return frozenset((*PROVIDERS, *ALIASES))
    async with async_session_maker() as session:
        return await hidden_providers(session, user.id)
