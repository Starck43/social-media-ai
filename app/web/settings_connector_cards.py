"""Settings presentation of the existing workspace IMAP catalog."""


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
