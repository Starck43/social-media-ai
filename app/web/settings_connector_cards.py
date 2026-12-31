"""Settings presentation of the workspace connector catalog."""


def yandex_calendar_write_enabled() -> bool:
    from app.core.config import settings
    from app.services.calendar.service import CAPABILITY
    from app.services.commands.ledger import _is_capability_enabled
    from app.services.commands.registry import get_capability

    return settings.CALENDAR_EVENT_WRITE_ENABLED and _is_capability_enabled(get_capability(CAPABILITY))


def connector_readiness():
    """Deployment requirements only. Actor grants and product plans apply separately."""
    from app.core.config import settings
    from app.integrations.email.gmail_connection import gmail_configured
    from app.services.connections.provider_oauth import (
        mailru_mail_oauth_configured,
        slack_oauth_configured,
        yandex_calendar_oauth_configured,
        yandex_mail_oauth_configured,
    )
    from app.services.file_workspace.yandex_oauth import oauth_configured
    from app.web.source_connect import google_calendar_oauth_configured

    return {
        "vk": bool((settings.VK_APP_ID or "").strip()),
        "gmail": gmail_configured(),
        "yandex_mail": yandex_mail_oauth_configured(),
        "mailru_mail": mailru_mail_oauth_configured(),
        "google_calendar": google_calendar_oauth_configured(),
        "yandex_calendar": yandex_calendar_oauth_configured(),
        "yandex_disk": oauth_configured(),
        "slack": slack_oauth_configured(),
    }


def visible_connector_cards(cards, *, readiness, superuser, workspace_rows, calendars, vk_state):
    """Keep revocation available for the actor's saved connections even after configuration removal."""
    active = {row["provider_id"] for row in workspace_rows if row.get("is_active")}
    active.update(item["provider"] for item in calendars if item.get("provider") and item.get("is_active", True))
    if vk_state in {"connected", "renewable", "renewal_unverified", "reauth"}:
        active.add("vk")
    if "gmail_api" in active:
        active.add("gmail")

    visible = []
    for card in cards:
        key = card.get("card_key", card["platform"])
        if readiness.get(key, True):
            visible.append(card)
            continue
        saved = key in active or any(
            row.is_active and (key != "vk" or row.kind == "user_token") for row in card.get("rows", ())
        )
        if saved or superuser:
            visible.append(
                dict(
                    card,
                    show_unconfigured=superuser,
                    management_only=saved,
                    manual_kinds=(),
                    mail_attention=False,
                    provider_forms=(),
                )
            )
    return visible


def expand_mail_cards(cards, rows, can_write):
    """Keep the email capability decision; never use another provider's rows for status."""
    catalog = []
    for card in cards:
        if card["platform"] != "email" or not card["provider_forms"]:
            catalog.append(card)
            continue
        for provider in card["provider_forms"]:
            accounts = [row for row in rows if row.get("provider_id") == provider.id]
            active = [row for row in accounts if row.get("is_active")]
            unverified = any(row.get("state") != "verified" for row in active)
            catalog.append(
                {
                    **card,
                    "card_key": provider.id,
                    "title": "Другой почтовый ящик" if provider.id == "custom_mail" else provider.label,
                    "provider": provider,
                    "provider_forms": (provider,),
                    "mail_accounts": accounts,
                    "mail_count": len(active),
                    "mail_unverified": unverified,
                    "mail_attention": bool(card.get("plan_allowed", True) and can_write and unverified),
                    # Historical email keys are not evidence about any particular modern mailbox.
                    "rows": [],
                }
            )
    return catalog


async def onec_tile_state(*, tenant_id, actor_id, rows, can_view, can_write):
    """Never infer 1C health from an old key, another owner's row, or a failed read."""
    from app.integrations.onec.connections import OneCConnectionService
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.web.source_connect import workspace_state

    if not can_view:
        return "unavailable"
    if not any(row.get("provider_id") == "onec" and row.get("is_active") for row in rows):
        return "add"
    try:
        # Same provider-specific permission check and scoped rows as the opened dialog.
        owned = await OneCConnectionService().list_for_actor(tenant_id=tenant_id, actor_id=actor_id)
    except ConnectionDenied:
        return "unavailable"
    return workspace_state("onec", owned, can_write)
