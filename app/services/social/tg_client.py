"""Telegram Bot API operations and pure normalization helpers.

Personal MTProto pull belongs to the bounded queued runtime and its guarded
staging transaction, not this raw-client interface. No user-vault or environment
session is read here. Bot API push/sending retains its independent contract.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from app.core.config import settings
from app.models import Source
from app.services.social.base import BaseClient
from app.services.social.telegram_modes import is_bot_push
from app.types import SourceType

logger = logging.getLogger(__name__)

# Source.params["mode"] values (see docs/connectors/COLLECTION.md).
MODE_API = "api"  # L1: Bot API push via listener -> ingest; pull is a no-op
MODE_USER = "user"  # L2: MTProto user session pull (Telethon)
MODE_AUTO = "auto"  # Personal pull requires explicit new-store grant; no fallback.


class TelegramClient(BaseClient):
    """Bot API push/sending plus normalization, never a personal pull permit."""

    default_platform_key: str | None = "telegram"

    async def collect_data(self, source: Source, content_type: str = "posts") -> list[Any] | list[dict | None]:
        """L1 no-op only; personal history requires the guarded collector path."""
        if is_bot_push(source.params):
            return []  # Independent Bot API push path, never a personal pull.
        from app.services.social.credentials import AuthorizationRequired

        raise AuthorizationRequired(
            "Личный сбор Telegram требует защищённого задания",
            platform="telegram",
            hint="Выберите личный аккаунт источника и создайте новое задание. Перехода к старой сессии нет.",
        )

    @staticmethod
    def _watermark_id(source: Source) -> int:
        try:
            return int(
                (source.params or {}).get("telegram_l2_last_item_id", getattr(source, "last_item_id", None)) or 0
            )
        except (TypeError, ValueError):
            return 0

    def _pull_start_date(self, source: Source) -> Optional[datetime]:
        """Lower date bound for a first/forced L2 pull (no watermark yet)."""
        params = source.params or {}
        cli_dates = params.get("cli_dates") or {}
        start = cli_dates.get("start_date") if cli_dates else None
        if not start:
            start = getattr(source, "last_checked", None) or getattr(source, "date_from", None)
        if not start:
            return None
        try:
            return self._convert_to_datetime(start)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Cannot parse Telegram pull start date {start!r}: {e}")
            return None

    @staticmethod
    def _entity_ref(external_id: str) -> Any:
        """Map a Telegram `external_id` to something Telethon can resolve.

        Bot API chat ids and MTProto peer ids differ: channels are stored as
        `-100<channel_id>` (or the bare id), basic groups as negative ints,
        public chats as @username or t.me links.
        """
        ref = external_id.strip()
        if ref.startswith("-100") and ref[4:].isdigit():
            from telethon.tl.types import PeerChannel

            return PeerChannel(int(ref[4:]))
        if ref.lstrip("-").isdigit():
            number = int(ref)
            if number < 0:
                from telethon.tl.types import PeerChat

                return PeerChat(-number)
            from telethon.tl.types import PeerUser

            return PeerUser(number)
        if "t.me/" in ref:
            ref = ref.split("t.me/", 1)[1].strip("/")
        if ref and not ref.startswith("@"):
            ref = "@" + ref
        return ref

    async def _resolve_entity(self, client: Any, source: Source) -> Any:
        ref = self._entity_ref(source.external_id or "")
        try:
            return await client.get_entity(ref)
        except (ValueError, TypeError) as e:
            logger.error(
                f"Telegram entity {source.external_id!r} not resolvable for source {source.id}: {e} - "
                "is the session account a member of that chat?"
            )
            return None

    @staticmethod
    def _media_placeholders(media: Any) -> list[dict[str, Any]]:
        """Recognize direct MTProto photos/videos without resolving file references.

        A caption is not proof that its media was analyzed. Missing references
        must reach staging as placeholders, never as token-bearing Bot API URLs.
        Unsupported documents/web previews remain outside this bounded contract.
        """
        kind = media.get("_") if type(media) is dict else type(media).__name__
        if kind == "MessageMediaPhoto":
            return [{"type": "image", "url": None}]
        if kind != "MessageMediaDocument":
            return []
        document = media.get("document") if type(media) is dict else getattr(media, "document", None)
        mime = document.get("mime_type") if type(document) is dict else getattr(document, "mime_type", None)
        attributes = document.get("attributes") if type(document) is dict else getattr(document, "attributes", None)
        video_attribute = (
            any(
                (attribute.get("_") if type(attribute) is dict else type(attribute).__name__)
                == "DocumentAttributeVideo"
                for attribute in attributes
                if attribute is not None
            )
            if type(attributes) is list
            else False
        )
        if (type(mime) is str and mime.lower().startswith("video/")) or video_attribute:
            return [{"type": "video", "url": None}]
        return []

    def _normalize_message(self, message: Any, source: Source) -> Optional[dict]:
        """Telethon Message -> the shared normalized content-item contract.

        Keys match `ingest.normalize_channel_post` and `_normalize_response` so
        the analyzer cannot tell L1 and L2 items apart. The `external_id` is
        built from `Source.external_id` (the Bot API chat id the push path also
        uses), because `dedup.item_hash` hashes it: the same post arriving via
        push and later pulled via L2 must produce the same hash, so overlap
        never pays twice.
        """
        text = getattr(message, "text", None) or getattr(message, "message", None)
        attachments = self._media_placeholders(getattr(message, "media", None))
        if not text and not attachments:
            return None  # service/unsupported media: no eligible content
        text = text or ""

        peer = getattr(message, "peer_id", None)
        chat_id = (
            getattr(message, "chat_id", None)
            or getattr(peer, "channel_id", None)
            or getattr(peer, "chat_id", None)
            or ""
        )

        reactions_count = 0
        reactions = getattr(message, "reactions", None)
        for result in getattr(reactions, "results", None) or []:
            reactions_count += getattr(result, "count", 0) or 0

        replies = getattr(message, "replies", None)
        source_type = source.source_type
        item = {
            "id": str(message.id),
            "external_id": f"{source.external_id or chat_id}_{message.id}",
            "text": text,
            "date": getattr(message, "date", None) or datetime.now(timezone.utc),
            "views": getattr(message, "views", 0) or 0,
            "forwards": getattr(message, "forwards", 0) or 0,
            "reactions": reactions_count,
            "comments": getattr(replies, "replies", 0) if replies else 0,
            "metric_availability": {
                "reactions": reactions is not None,
                "comments": replies is not None,
                "views": getattr(message, "views", None) is not None,
            },
            "source_type": getattr(source_type, "value", source_type) or "channel",
            "platform": "telegram",
            "message_type": "post" if getattr(message, "is_channel", False) else "message",
            "from_id": getattr(message, "sender_id", None),
            "peer_id": chat_id,
            "is_pinned": bool(getattr(message, "pinned", False)),
            "edit_date": getattr(message, "edit_date", None),
        }
        chat_obj = getattr(message, "chat", None)
        chat_username = getattr(chat_obj, "username", None) if chat_obj is not None else None
        if isinstance(chat_username, str) and chat_username.strip().lstrip("@") and getattr(message, "id", None):
            handle = chat_username.strip().lstrip("@")
            if handle.replace("_", "").isalnum() and str(message.id).isdigit():
                item["permalink"] = f"https://t.me/{handle}/{message.id}"
        if getattr(message, "media", None):
            item["has_media"] = True
            item["media_type"] = type(message.media).__name__
        if attachments:
            item["attachments"] = attachments
        return item

    def _normalize_comment(self, message: Any, source: Source, parent_post: dict[str, Any]) -> Optional[dict]:
        """Normalize a Telegram discussion reply into the shared comment contract."""
        item = self._normalize_message(message, source)
        if item is None:
            return None
        parent_ext = str(parent_post.get("external_id") or f"{source.external_id}_{parent_post.get('id')}")
        parent_id = str(parent_post.get("id") or "")
        item["content_type"] = "comment"
        item["message_type"] = "comment"
        item["parent_id"] = parent_id
        if "source_external_id" in parent_post:
            item["source_external_id"] = parent_post["source_external_id"]
        item["parent_external_id"] = parent_ext
        item["external_id"] = f"{parent_ext}_comment_{message.id}"
        return item

    @staticmethod
    def _resolve_actor_scope(
        *,
        tenant_id: int | None = None,
        actor_id: int | None = None,
    ) -> tuple[int, int]:
        from app.services.social.credentials import AuthorizationRequired

        tid, uid = tenant_id, actor_id
        if not (type(tid) is int and tid > 0 and type(uid) is int and uid > 0):
            raise AuthorizationRequired(
                "Для поиска в Telegram требуется активная рабочая сессия",
                platform="telegram",
                hint="Подключите Telegram в разделе «Настройки → Telegram в пространстве».",
            )
        return tid, uid

    async def search_groups(
        self,
        query: str,
        *,
        count: int = 30,
        kind: str = "community",
        tenant_id: int | None = None,
        actor_id: int | None = None,
        grant_id: int | None = None,
        authorization_revision: int | None = None,
    ) -> list[dict[str, Any]]:
        """Search Telegram channels and groups via the actor's fenced workspace grant."""
        from app.services.social.telegram_runtime import telegram_actor_search_entities

        tid, uid = self._resolve_actor_scope(tenant_id=tenant_id, actor_id=actor_id)
        return await telegram_actor_search_entities(
            tenant_id=tid,
            actor_id=uid,
            query=query,
            kind=kind,
            limit=count,
            grant_id=grant_id,
            authorization_revision=authorization_revision,
        )

    async def search_users(
        self,
        query: str,
        *,
        count: int = 30,
        tenant_id: int | None = None,
        actor_id: int | None = None,
        grant_id: int | None = None,
        authorization_revision: int | None = None,
    ) -> list[dict[str, Any]]:
        """Search Telegram users via the actor's fenced workspace grant."""
        from app.services.social.telegram_runtime import telegram_actor_search_entities

        tid, uid = self._resolve_actor_scope(tenant_id=tenant_id, actor_id=actor_id)
        return await telegram_actor_search_entities(
            tenant_id=tid,
            actor_id=uid,
            query=query,
            kind="user",
            limit=count,
            grant_id=grant_id,
            authorization_revision=authorization_revision,
        )

    async def search_posts(
        self,
        query: str,
        *,
        since: Any = None,
        until: Any = None,
        count: int = 50,
        owner_ids: list[str] | tuple[str, ...] | None = None,
        tenant_id: int | None = None,
        actor_id: int | None = None,
        grant_id: int | None = None,
        authorization_revision: int | None = None,
    ) -> list[dict[str, Any]]:
        """Search Telegram messages via the actor's fenced workspace grant."""
        from app.services.social.telegram_runtime import telegram_actor_search_posts

        tid, uid = self._resolve_actor_scope(tenant_id=tenant_id, actor_id=actor_id)
        return await telegram_actor_search_posts(
            tenant_id=tid,
            actor_id=uid,
            query=query,
            since=since,
            until=until,
            limit=count,
            owner_ids=owner_ids,
            grant_id=grant_id,
            authorization_revision=authorization_revision,
        )

    async def fetch_comments(
        self,
        chat_ref: str,
        post_id: int,
        *,
        count: int = 50,
        tenant_id: int | None = None,
        actor_id: int | None = None,
        grant_id: int | None = None,
        authorization_revision: int | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch discussion replies for a Telegram post."""
        from app.services.social.telegram_runtime import telegram_actor_fetch_comments

        tid, uid = self._resolve_actor_scope(tenant_id=tenant_id, actor_id=actor_id)
        return await telegram_actor_fetch_comments(
            tenant_id=tid,
            actor_id=uid,
            chat_ref=chat_ref,
            post_id=post_id,
            limit=count,
            grant_id=grant_id,
            authorization_revision=authorization_revision,
        )

    async def fetch_profiles(
        self,
        ids: list[str] | tuple[str, ...],
        *,
        tenant_id: int | None = None,
        actor_id: int | None = None,
        grant_id: int | None = None,
        authorization_revision: int | None = None,
    ) -> list[dict[str, Any]]:
        """Resolve public profile metadata for Telegram users/channels."""
        from app.services.social.telegram_runtime import telegram_actor_fetch_profiles

        tid, uid = self._resolve_actor_scope(tenant_id=tenant_id, actor_id=actor_id)
        return await telegram_actor_fetch_profiles(
            tenant_id=tid,
            actor_id=uid,
            ids=ids,
            grant_id=grant_id,
            authorization_revision=authorization_revision,
        )

    def _extract_items_from_response(self, response: dict) -> list:
        if not response:
            return []
        return response.get("messages", []) if isinstance(response, dict) else list(response)

    def _should_stop_pagination(self, response: dict, items: list, page_size: int, total_collected: int) -> bool:
        return len(items) < page_size

    def _build_paginated_response(self, all_items: list) -> dict:
        return {"messages": all_items}

    def _get_api_method(self, source_type: SourceType, content_type: str) -> str:
        """Telegram has no REST method map: L2 pull is `iter_messages`, L1 is push.

        Present only to satisfy `BaseClient`; `collect_data` is overridden and
        never enters the shared httpx collection path.
        """
        return "iter_messages"

    def _build_params(self, source: Source, method: str) -> dict:
        """Collection knobs for the L2 pull, read from `Source.params`.

        Same abstract-method note as `_get_api_method`. Date cursors live in
        `_pull_start_date`, the message-id cursor in `Source.last_item_id`.
        """
        collection = (source.params or {}).get("collection") or {}
        return {"entity": source.external_id, "limit": int(collection.get("limit", 100))}

    def _normalize_response(self, raw_data: dict, source_type: SourceType) -> list[dict[str, Any]]:
        """
        Normalize Telegram API response to unified format.

        Converts Telethon message objects to common format:
        - id: Message ID
        - text: Message text content
        - date: Publication datetime
        - reactions: Reaction count
        - views: View count
        - forwards: Forward count

        Args:
                        raw_data: Raw response from Telethon (list of messages)
                        source_type: Type of source

        Returns:
                        List of normalized content items
        """
        # Telethon returns list of Message objects or dict representation
        messages = raw_data.get("messages", []) if isinstance(raw_data, dict) else raw_data

        if not messages:
            logger.info("No messages in Telegram response")
            return []

        normalized = []
        for msg in messages:
            try:
                # Handle both dict and object responses
                if hasattr(msg, "to_dict"):
                    msg = msg.to_dict()

                # Extract message content
                text = msg.get("message", "") or msg.get("text", "")

                # Extract engagement metrics
                views = msg.get("views", 0) or 0
                forwards = msg.get("forwards", 0) or 0

                # Reactions (if available)
                reactions_data = msg.get("reactions", {})
                reactions_count = 0
                if reactions_data and isinstance(reactions_data, dict):
                    results = reactions_data.get("results", [])
                    reactions_count = sum(r.get("count", 0) for r in results)

                # Build normalized item
                normalized_item = {
                    "id": str(msg.get("id", "")),
                    "external_id": f"{msg.get('peer_id', {})}_{msg.get('id', '')}",
                    "text": text,
                    "date": (
                        msg.get("date")
                        if isinstance(msg.get("date"), datetime)
                        else datetime.fromtimestamp(msg.get("date", 0))
                    ),
                    # Engagement metrics
                    "views": views,
                    "forwards": forwards,
                    "reactions": reactions_count,
                    "comments": msg.get("replies", {}).get("replies", 0) if msg.get("replies") else 0,
                    "metric_availability": {
                        "reactions": isinstance(msg.get("reactions"), dict),
                        "comments": isinstance(msg.get("replies"), dict),
                        "views": msg.get("views") is not None,
                    },
                    "replies": msg.get("replies", {}).get("replies", 0) if msg.get("replies") else 0,
                    # Metadata
                    "source_type": source_type.value if source_type else "unknown",
                    "platform": "telegram",
                    "message_type": "post" if msg.get("post") else "message",
                    # Additional Telegram-specific fields
                    "from_id": msg.get("from_id"),
                    "peer_id": msg.get("peer_id"),
                    "is_pinned": msg.get("pinned", False),
                    "edit_date": msg.get("edit_date"),
                }

                # Include media info if present
                if msg.get("media"):
                    normalized_item["has_media"] = True
                    media = msg["media"]
                    if hasattr(media, "__class__"):
                        normalized_item["media_type"] = media.__class__.__name__
                    elif isinstance(media, dict):
                        normalized_item["media_type"] = media.get("_", "unknown")
                    attachments = self._media_placeholders(media)
                    if attachments:
                        normalized_item["attachments"] = attachments

                normalized.append(normalized_item)

            except Exception as e:
                logger.error(f"Error normalizing Telegram message: {e}", exc_info=True)
                continue

        logger.info(f"Normalized {len(normalized)} Telegram messages from {len(messages)} raw messages")
        return normalized

    async def send_message(
        self,
        chat_id: int | str,
        text: str,
        dry_run: bool = True,
    ) -> dict:
        """Send a message to a Telegram chat.

        Args:
                chat_id: Chat ID or username
                text: Message text
                dry_run: If True, return payload without sending (default True)

        Returns:
                Dict with 'success', 'payload', and optionally 'message_id'
        """
        payload = {
            "chat_id": chat_id,
            "text": text,
        }

        if dry_run:
            logger.info(f"[DRY RUN] Telegram send_message: chat={chat_id}")
            return {"success": True, "dry_run": True, "payload": payload}

        try:
            from app.services.social.credentials import resolve_token

            token = await resolve_token("telegram", kind="bot_token")
            if not token:
                return {"success": False, "error": "No Telegram bot token available"}

            import httpx

            from app.services.social.platform_config import require_platform_param

            api_base = require_platform_param(self.platform, "api_base_url", default_kind="telegram")
            timeout = settings.TELEGRAM_REQUEST_TIMEOUT
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    f"{api_base}/bot{token}/sendMessage",
                    json=payload,
                    timeout=timeout,
                )
                data = resp.json()

            if not data.get("ok"):
                return {"success": False, "error": data.get("description", "Unknown error")}

            message_id = data.get("result", {}).get("message_id")
            return {"success": True, "dry_run": False, "message_id": message_id, "payload": payload}

        except Exception as e:
            logger.error(f"Telegram send_message failed: {e}", exc_info=True)
            return {"success": False, "error": str(e)}
