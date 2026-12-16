"""Personal connector indicators for Sources. Never infer access from a source owner's token."""

from app.core.config import settings
from app.integrations.catalog import WORKSPACE_PROVIDER_IDS
from app.integrations.catalog.task_capabilities import connector_product_capabilities
from app.models.managers.workspace_connection_manager import ConnectionDenied, workspace_connections
from app.services.social.connections import connection_status
from app.services.social.connector_authorizations import connector_authorizations
from app.services.tenancy.entitlements import decide

from .deps import perms_can


def google_calendar_oauth_configured() -> bool:
    client_id = (getattr(settings, "GOOGLE_CALENDAR_CLIENT_ID", "") or "").strip()
    secret_raw = getattr(settings, "GOOGLE_CALENDAR_CLIENT_SECRET", None)
    client_secret = (
        secret_raw.get_secret_value().strip()
        if hasattr(secret_raw, "get_secret_value")
        else str(secret_raw or "").strip()
    )
    public_base = (getattr(settings, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    return bool(client_id and client_secret and public_base.startswith("https://"))


def vk_state(status):
    if status.state == "connected":
        return "saved" if status.manual_token else "connected"
    if status.state in {"reauth", "renewal_unverified", "renewable"}:
        return "renew" if status.can_connect else "unavailable"
    return "add"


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
    can_connect = can_create and (oauth_configured if platform == "google_calendar" else True)
    if "reauth" in active:
        return "renew" if can_connect else "unavailable"
    if active == {"verified"}:
        return "connected"
    if active:
        return "saved" if can_create else "unavailable"
    return "add" if can_connect else "unavailable"


def slack_state(rows, can_write, *, oauth_configured=False):
    active = {row["state"] for row in rows if row.get("is_active") and row.get("provider_id") == "slack"}
    if "reauth" in active:
        return "renew" if (can_write and oauth_configured) else "unavailable"
    if active == {"verified"}:
        return "connected"
    if active:
        return "saved" if can_write else "unavailable"
    return "add" if (can_write and oauth_configured) else "unavailable"


async def telegram_state(accounts, can_attach, **scope):
    revisions = {(row["authorization_id"], row["revision"]) for row in accounts}
    if revisions:
        grants = await connector_authorizations.list_grants(**scope)
        if any(
            row["is_active"] and (row["authorization_id"], row["authorization_revision"]) in revisions for row in grants
        ):
            return "connected"
    return "add" if can_attach else "unavailable"


async def panel_states(request):
    actor = request.state.web_user.id
    scope = {"tenant_id": request.state.tenant_id, "actor_id": actor}
    states = {"vk": vk_state(await connection_status("vk", actor))}
    try:
        rows, write = await workspace_connections.list_for_actor(**scope)
    except ConnectionDenied:
        rows, write = [], False
    for platform in ("email", "onec", "yandex_disk", "mailru_cloud"):
        states[platform] = workspace_state(platform, rows, write)
    can_calendar = perms_can(request, "plannertask", "create")
    gcal_ready = google_calendar_oauth_configured()
    states["google_calendar"] = calendar_state("google_calendar", rows, can_calendar, oauth_configured=gcal_ready)
    states["yandex_calendar"] = calendar_state("yandex_calendar", rows, can_calendar)
    states["slack"] = slack_state(rows, write, oauth_configured=False)
    try:
        accounts, attach = await connector_authorizations.list_reusable(**scope)
        states["telegram"] = await telegram_state(accounts, attach, **scope)
    except ConnectionDenied:
        states["telegram"] = "unavailable"
    tenant = getattr(request.state, "tenant", None)
    for platform in states:
        caps = connector_product_capabilities(platform)
        if caps and (tenant is None or hasattr(tenant, "plan")) and not decide(tenant, caps).allowed:
            states[platform] = "unavailable"
    return states
