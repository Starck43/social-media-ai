"""Additional global service restrictions. Workspace/plan checks still apply."""

from collections.abc import Mapping

from sqlalchemy import and_, func, not_, or_, select

from app.integrations.catalog import PROVIDERS
from app.models import ConnectorProvider, PlatformRole, User, WorkspaceConnection

ALIASES = {"gmail_api": "gmail", "1c": "onec", "jira": "jira_cloud"}
_MAIL_DOMAINS = {
    "gmail.com": "gmail",
    "googlemail.com": "gmail",
    "yandex.ru": "yandex_mail",
    "mail.ru": "mailru_mail",
}
# The IMAP egress seam strips trailing whitespace before stripping DNS root dots.
_TRAILING_SPACE = "".join(chr(code) for code in range(0x3001) if chr(code).isspace())


def connection_visible_clause(hidden: frozenset[str]):
    """Apply the catalog and effective IMAP policy to stored connection queries."""
    visible = WorkspaceConnection.provider_id.not_in(hidden)
    domains = [domain for domain, provider in _MAIL_DOMAINS.items() if provider in hidden]
    if not domains or "custom_mail" in hidden:
        return visible
    login = func.lower(WorkspaceConnection.config["account_login"].as_string())
    login = func.rtrim(func.rtrim(func.coalesce(login, ""), _TRAILING_SPACE), ".")
    matches = or_(login.in_(domains), *(login.endswith(f"@{domain}") for domain in domains))
    return and_(visible, not_(and_(WorkspaceConnection.provider_id == "custom_mail", matches)))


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


async def provider_allowed(session, actor_id: int, provider_id: str, *, config=None) -> bool:
    hidden = await hidden_providers(session, actor_id)
    if provider_id in hidden:
        return False
    if provider_id == "custom_mail" and isinstance(config, Mapping):
        login = str(config.get("account_login") or "")
        domain = login.rsplit("@", 1)[-1].lower().rstrip().rstrip(".")
        return _MAIL_DOMAINS.get(domain) not in hidden
    return True


async def hidden_for_user(user) -> frozenset[str]:
    from app.core.database import async_session_maker

    if not getattr(user, "is_active", False):
        return frozenset((*PROVIDERS, *ALIASES))
    async with async_session_maker() as session:
        return await hidden_providers(session, user.id)
