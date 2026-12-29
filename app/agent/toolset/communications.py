"""Thread-reply chat surface (P15-T08): preview only, never a send path.

The agent may read a thread's reply origin and draft a reply text, but it cannot
create or schedule an outbox item. A draft goes back to the person, who approves
it through the existing outbox decision surface.
"""

from typing import Any

from pydantic import ValidationError

from app.services.communications.reply import ReplyUnavailable


async def reply_preview(thread_id: int, inbound_message_id: int) -> dict[str, Any]:
    """Return the verified origin and the exact reply the person may approve.

    No outbox row is created: `create_reply_draft` is deliberately not called from
    chat, so an agent can never mint a sendable message on its own.
    """
    try:
        return await _preview(thread_id, inbound_message_id)
    except (ValidationError, ValueError):
        return {"error": "Invalid reply source", "code": "reply_invalid_source"}
    except (PermissionError, ReplyUnavailable):
        return {"error": "Reply unavailable", "code": "reply_unavailable"}


async def _preview(thread_id: int, inbound_message_id: int) -> dict[str, Any]:
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.models import ContactIdentity
    from app.models.communications.message import MessageThread, UnifiedMessage
    from app.services.communications.contact_timeline import timeline_origin
    from app.services.communications.outbox_store import current_actor
    from app.services.communications.reply import reply_authority, select_email_origin
    from app.types import ActionType

    if not isinstance(thread_id, int) or not isinstance(inbound_message_id, int):
        raise ValueError("invalid_reply_source")
    if thread_id < 1 or inbound_message_id < 1:
        raise ValueError("invalid_reply_source")
    async with async_session_maker() as session:
        tenant, actor = await current_actor(session, ActionType.VIEW)
        await reply_authority(session, tenant, actor)
        try:
            await timeline_origin(session, inbound_message_id, thread_id)
        except (PermissionError, LookupError, ValueError):
            raise ReplyUnavailable("reply_origin_unavailable") from None
        thread = await session.scalar(
            select(MessageThread).where(MessageThread.tenant_id == tenant, MessageThread.id == thread_id)
        )
        inbound = await session.scalar(
            select(UnifiedMessage).where(UnifiedMessage.tenant_id == tenant, UnifiedMessage.id == inbound_message_id)
        )
        if thread is None or inbound is None:
            raise ReplyUnavailable("reply_origin_unavailable")
        identities = list(
            (
                await session.scalars(
                    select(ContactIdentity).where(
                        ContactIdentity.tenant_id == tenant, ContactIdentity.contact_id == thread.contact_id
                    )
                )
            ).all()
        )
        origin = select_email_origin(thread, inbound, identities)
        return {
            "thread_id": thread_id,
            "inbound_message_id": inbound_message_id,
            "contact_id": origin.contact_id,
            "connection_id": origin.connection_id,
            "from_identity_id": origin.identity_id,
            "decision_surface": "/web/communications",
            "writes": False,
        }


async def contact_timeline(contact_id: int, limit: int = 20, cursor: str | None = None) -> dict[str, Any]:
    """Summarize only this authorized page, never feed private headers or thread text to a model."""
    from app.core.database import async_session_maker
    from app.services.communications.inbox import list_contact_messages

    try:
        async with async_session_maker() as session:
            page = await list_contact_messages(session, contact_id, limit=limit, cursor=cursor)
    except (PermissionError, LookupError, ValueError):
        return {"error": "Contact timeline unavailable", "code": "timeline_unavailable"}
    items = [
        {
            **{
                k: row[k]
                for k in ("id", "channel", "provider_id", "connection_id", "thread_id", "direction", "is_unavailable")
            },
            "sent_at": row["sent_at"].isoformat(),
        }
        for row in page["items"]
    ]
    return {
        "contact_id": contact_id,
        "coverage": page["coverage"],
        "next_cursor": page["next_cursor"],
        "page_summary": {
            direction: sum(row["direction"] == direction for row in items) for direction in ("inbound", "outbound")
        },
        "items": items,
        "writes": False,
    }


async def propose_contact_merge(source_contact_id: int, target_contact_id: int) -> dict[str, Any]:
    from app.core.database import async_session_maker
    from app.services.contacts.decisions import ContactDecisionUnavailable, local_merge_available, propose_local_merge

    if not local_merge_available():
        return {"code": "contact_merge_unavailable", "merged": False}
    try:
        async with async_session_maker.begin() as session:
            review_id = await propose_local_merge(session, source_contact_id, target_contact_id)
    except (PermissionError, ContactDecisionUnavailable):
        return {"code": "contact_merge_unavailable", "merged": False}
    return {
        "review_id": review_id,
        "status": "needs_human_review",
        "href": "/web/contacts#contact-merge-review",
        "merged": False,
    }


async def preview_contact_profile_share(message_id: int, contact_id: int) -> dict[str, Any]:
    from app.core.database import async_session_maker
    from app.services.contacts.shared_profiles import ShareUnavailable, preview_shared_profile

    try:
        async with async_session_maker() as session:
            await preview_shared_profile(session, message_id=message_id, contact_id=contact_id)
    except (PermissionError, ShareUnavailable):
        return {"status": "profile_unavailable", "writes": False}
    return {
        "status": "needs_user_sharing_approval",
        "href": f"/web/contacts/profiles?contact_id={contact_id}&message_id={message_id}",
        "writes": False,
    }


def register_communications_tools():
    from app.agent.tools import TOOL_REGISTRY, tool
    from app.core.access_catalog import resolve_permission_key

    if resolve_permission_key("comms.outbox.view") is None:
        raise ValueError("comms_catalog_not_registered")
    if "contact_timeline" not in TOOL_REGISTRY:
        tool(
            name="contact_timeline",
            description=(
                "Сводка личной переписки по ID контакта: каналы, аккаунты, цепочки, даты и количество "
                "входящих и исходящих на странице. История неполная. Без текста и отправки."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "contact_id": {"type": "integer", "minimum": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "cursor": {"type": "string", "pattern": "^[A-Za-z0-9_=-]{1,512}$"},
                },
                "required": ["contact_id"],
                "additionalProperties": False,
            },
            required_permission="comms.message.view",
            confirm=False,
        )(contact_timeline)
    if "preview_contact_profile_share" not in TOOL_REGISTRY:
        tool(
            name="preview_contact_profile_share",
            description="Подготовить ссылку на подтверждение подключения профиля из выбранного прямого письма к карточке. Не делиться данными автоматически.",
            parameters={
                "type": "object",
                "properties": {
                    "message_id": {"type": "integer", "minimum": 1},
                    "contact_id": {"type": "integer", "minimum": 1},
                },
                "required": ["message_id", "contact_id"],
                "additionalProperties": False,
            },
            required_permission="contacts.contact.update",
        )(preview_contact_profile_share)
    if "propose_contact_merge" not in TOOL_REGISTRY:
        tool(
            name="propose_contact_merge",
            description=(
                "Создать предложение объединить две локальные карточки по указанным ID. "
                "Укажи, какую карточку оставить. Не выводи совпадение из одного имени. "
                "Само объединение возможно только после подтверждения человеком в Контактах или на странице Сегодня."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "source_contact_id": {"type": "integer", "minimum": 1},
                    "target_contact_id": {"type": "integer", "minimum": 1},
                },
                "required": ["source_contact_id", "target_contact_id"],
                "additionalProperties": False,
            },
            required_permission="contacts.contact.update",
        )(propose_contact_merge)
    if "reply_preview" not in TOOL_REGISTRY:
        tool(
            name="reply_preview",
            description=(
                "Показать проверенный источник ответа в потоке: контакт, подключение и отправителя, "
                "плюс ссылку на место, где человек утвердит ответ. Ничего не создаёт и не отправляет."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "thread_id": {"type": "integer", "minimum": 1},
                    "inbound_message_id": {"type": "integer", "minimum": 1},
                },
                "required": ["thread_id", "inbound_message_id"],
                "additionalProperties": False,
            },
            required_permission="comms.outbox.view",
            confirm=False,
        )(reply_preview)
