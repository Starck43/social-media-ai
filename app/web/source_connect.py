"""Personal connector indicators for Sources. Never infer access from a source owner's token."""

from app.core.config import settings
from app.integrations.catalog import WORKSPACE_PROVIDER_IDS
from app.integrations.catalog.task_capabilities import connector_product_capabilities
from app.integrations.oauth.google_origin import google_origin
from app.models.managers.workspace_connection_manager import ConnectionDenied, workspace_connections
from app.services.social.connections import connection_status
from app.services.social.connector_authorizations import connector_authorizations
from app.services.tenancy.entitlements import decide

from .deps import perms_can
from .settings_connections import load_slack_connections_view


def google_calendar_oauth_configured() -> bool:
    client_id = (getattr(settings, "GOOGLE_CALENDAR_CLIENT_ID", "") or "").strip()
    secret_raw = getattr(settings, "GOOGLE_CALENDAR_CLIENT_SECRET", None)
    client_secret = (
        secret_raw.get_secret_value().strip()
        if hasattr(secret_raw, "get_secret_value")
        else str(secret_raw or "").strip()
    )
    public_base = google_origin(getattr(settings, "PUBLIC_BASE_URL", "") or "")
    return bool(client_id and client_secret and public_base)


def vk_state(status):
    if status.state == "connected":
        return "saved" if status.manual_token else "connected"
    if status.state in {"renewal_unverified", "renewable"}:
        return "connected" if not status.needs_action else ("renew" if status.can_connect else "unavailable")
    if status.state == "reauth":
        return "renew" if status.can_connect else "unavailable"
    return "add" if status.can_connect and status.state != "unconfigured" else "unavailable"


def workspace_state(platform, rows, can_write):
    providers = WORKSPACE_PROVIDER_IDS if platform == "email" else {platform}
    active = {row["state"] for row in rows if row["is_active"] and row.get("provider_id", platform) in providers}
    # A different verified account must not hide a failed check or a new, unchecked password.
    if "reauth" in active:
        return "renew" if can_write else "unavailable"
    if active == {"verified"}:
        return "connected"
    if not can_write:
        return "unavailable"
    return "saved" if active else "add"


def calendar_state(platform, rows, can_create, *, oauth_configured=True):
    active = {row["state"] for row in rows if row.get("is_active") and row.get("provider_id") == platform}
    can_connect = can_create and oauth_configured
    if "reauth" in active:
        return "renew" if can_connect else "unavailable"
    if active == {"verified"}:
        return "connected"
    if active:
        return "saved" if can_connect else "unavailable"
    return "add" if can_connect else "unavailable"


def slack_state(rows, can_write, *, transport_enabled=False, oauth_configured=False):
    """Distinguish usable Slack access (verified + non-expired + transport) from saved authorization."""
    states = set()
    for row in rows:
        if not row.get("is_active"):
            continue
        if "provider_id" in row and row.get("provider_id") != "slack":
            continue
        usable = row.get("usable_state")
        if usable in {"connected", "saved", "reauth"}:
            states.add(
                "connected"
                if (usable == "connected" and transport_enabled)
                else ("saved" if usable == "connected" else usable)
            )
        else:
            raw_state = row.get("state")
            if raw_state == "reauth":
                states.add("reauth")
            elif raw_state == "verified" and transport_enabled:
                states.add("connected")
            else:
                states.add("saved")
    if "reauth" in states:
        return "renew" if (can_write and oauth_configured) else "unavailable"
    if states == {"connected"}:
        return "connected"
    if states:
        return "saved" if can_write else "unavailable"
    return "add" if (can_write and oauth_configured) else "unavailable"


async def telegram_choices(accounts, **scope):
    """Exclude only active grants for this exact personal session revision."""
    if not accounts:
        return []
    grants = await connector_authorizations.list_grants(**scope)
    active = {(row["authorization_id"], row["authorization_revision"]) for row in grants if row["is_active"]}
    return [row for row in accounts if (row["authorization_id"], row["revision"]) not in active]


async def telegram_state(accounts, can_attach, **scope):
    if len(await telegram_choices(accounts, **scope)) < len(accounts):
        return "connected"
    return "add" if can_attach else "unavailable"


async def panel_states(request):
    from app.services.connections.provider_oauth import slack_oauth_configured, yandex_calendar_oauth_configured
    from app.services.file_workspace.yandex_oauth import oauth_configured as disk_configured

    actor = request.state.web_user.id
    tenant_id = request.state.tenant_id
    scope = {"tenant_id": tenant_id, "actor_id": actor}
    vk = await connection_status("vk", actor)
    states = {"vk": vk_state(vk)}
    ready = {
        "vk": vk.state != "unconfigured",
        "yandex_disk": disk_configured(),
        "google_calendar": google_calendar_oauth_configured(),
        "yandex_calendar": yandex_calendar_oauth_configured(),
        "slack": slack_oauth_configured(),
    }
    try:
        rows, write = await workspace_connections.list_for_actor(**scope)
    except ConnectionDenied:
        rows, write = [], False
    for platform in ("max", "email", "onec", "yandex_disk", "mailru_cloud"):
        states[platform] = workspace_state(platform, rows, write)
    can_calendar = perms_can(request, "plannertask", "create")
    for platform in ("google_calendar", "yandex_calendar"):
        states[platform] = calendar_state(platform, rows, can_calendar, oauth_configured=ready[platform])
    slack_transport_enabled = (
        getattr(getattr(request, "app", None), "state", None) is not None
        and getattr(request.app.state, "task_provider_transport", None) is not None
    )
    slack_rows = await load_slack_connections_view(tenant_id, actor, rows, transport_enabled=slack_transport_enabled)
    states["slack"] = slack_state(
        slack_rows,
        write,
        transport_enabled=slack_transport_enabled,
        oauth_configured=ready["slack"],
    )
    try:
        accounts, attach = await connector_authorizations.list_reusable(**scope)
        states["telegram"] = await telegram_state(accounts, attach, **scope)
    except ConnectionDenied:
        states["telegram"] = "unavailable"
    missing = "unconfigured" if getattr(request.state.web_user, "is_superuser", False) else "unavailable"
    for platform, configured in ready.items():
        if not configured and states[platform] != "connected":
            states[platform] = missing
    tenant = getattr(request.state, "tenant", None)
    for platform in states:
        caps = connector_product_capabilities(platform)
        if caps and (tenant is None or hasattr(tenant, "plan")) and not decide(tenant, caps).allowed:
            states[platform] = "unavailable"
    return states
