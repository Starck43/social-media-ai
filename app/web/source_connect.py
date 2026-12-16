"""Personal connector indicators for Sources. Never infer access from a source owner's token."""

from app.integrations.catalog import WORKSPACE_PROVIDER_IDS
from app.integrations.catalog.task_capabilities import connector_product_capabilities
from app.models.managers.workspace_connection_manager import ConnectionDenied, workspace_connections
from app.services.social.connections import connection_status
from app.services.social.connector_authorizations import connector_authorizations
from app.services.tenancy.entitlements import decide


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
