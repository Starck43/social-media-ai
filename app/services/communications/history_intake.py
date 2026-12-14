"""Bounded metadata intake. No default transports, subscriptions or provider writes."""

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.core.permissions import get_current_user
from app.integrations.catalog import CATALOG_VERSION, WORKSPACE_PROVIDER_IDS
from app.integrations.email.imap_sync import ImapSyncError, validate_folder_list
from app.integrations.task_resource_pins import WorkspaceAccountPin
from app.models.managers.unified_message_manager import require_message_permission
from app.services.communications.ingest import ingest_telegram_update
from app.types import ActionType

PAGE_LIMIT = 100
JOURNAL_LIMIT = 1000


class HistoryUnavailable(PermissionError):
    """No authoritative page. Never advance the checkpoint on this exception."""


@dataclass(frozen=True)
class BotEnvelope:
    chat_id: int
    message_id: int
    sender_id: int
    sent_at: datetime
    outgoing: bool


@dataclass(frozen=True)
class BotPage:
    items: tuple[BotEnvelope, ...]
    complete: bool


@dataclass(frozen=True)
class HistoryBinding:
    account_pin: str
    grant_id: str
    chat_id: int | None = None
    folders: tuple[str, ...] = ()

    @property
    def digest(self):
        scope = (self.account_pin, self.grant_id, self.chat_id, self.folders)
        return hashlib.sha256(json.dumps(scope).encode()).hexdigest()


def history_binding(row) -> HistoryBinding | None:
    """A server-owned consent record, never inferred from provider, sender or a task parameter."""
    config = getattr(row, "config", None)
    if not isinstance(config, dict):
        return None
    if "history_intake" not in config:
        if "history_cursor" in config:
            # Dropping consent must not turn a journal into a legacy all-accounts source.
            raise HistoryUnavailable()
        return None
    consent = config["history_intake"]
    if (
        row.schema_version != CATALOG_VERSION
        or not isinstance(consent, dict)
        or consent.get("active") is not True
        or type(consent.get("owner_user_id")) is not int
        or consent["owner_user_id"] != row.owner_user_id
        or not row.account_key
        or consent.get("account_key") != row.account_key
    ):
        raise HistoryUnavailable()
    grant = consent.get("grant_id")
    try:
        if not isinstance(grant, str) or str(UUID(grant)) != grant:
            raise HistoryUnavailable()
        pin = WorkspaceAccountPin.from_connection(row).digest
        marker = config.get("history_cursor", {})
        if not isinstance(marker, dict) or marker.get("account", pin) != pin:
            raise HistoryUnavailable()
        if row.provider_id == "telegram" and row.auth_method == "bot_token":
            chat = consent.get("chat_id")
            if (
                type(chat) is int
                and 0 < abs(chat) < 2**63
                and config.get("connector_mode") != "personal"
                and not config.get("personal_telegram")
            ):
                return HistoryBinding(pin, grant, chat_id=chat)
        if row.provider_id in WORKSPACE_PROVIDER_IDS and row.auth_method == "app_password":
            folders = consent.get("folders")
            policy = config.get("imap_folders")
            if (
                isinstance(folders, list)
                and folders
                and isinstance(policy, list)
                and policy
                and config.get("account_login", row.account_key) == row.account_key
                and set(validate_folder_list(folders)) <= set(validate_folder_list(policy))
            ):
                return HistoryBinding(pin, grant, folders=validate_folder_list(folders))
    except ValueError as exc:
        raise HistoryUnavailable() from exc
    raise HistoryUnavailable()


_readers = ContextVar("correspondence_history_readers", default=(None, None))


@contextmanager
def history_reader_scope(*, telegram=None, imap=None):
    """Trusted composition only. Bot reads address one pre-authorized per-chat journal, not getUpdates."""
    token = _readers.set((telegram, imap))
    try:
        yield
    finally:
        _readers.reset(token)


def bot_membership(row, binding):
    """Bounded local row IDs attested by this grant, separate from the provider message key."""
    checkpoint = row.config.get("history_cursor", {})
    if not isinstance(checkpoint, dict):
        raise HistoryUnavailable()
    if checkpoint.get("binding") != binding.digest:
        return [], False
    ids = checkpoint.get("message_ids", [])
    truncated = checkpoint.get("truncated", False)
    if (
        not isinstance(ids, list)
        or len(ids) > JOURNAL_LIMIT
        or any(type(mid) is not int or mid <= 0 for mid in ids)
        or len(set(ids)) != len(ids)
        or type(truncated) is not bool
    ):
        raise HistoryUnavailable()
    return list(ids), truncated


def validate_page(page, *, chat_id, after, end):
    if (
        not isinstance(page, BotPage)
        or type(page.complete) is not bool
        or not isinstance(page.items, tuple)
        or len(page.items) > PAGE_LIMIT
        or (not page.complete and not page.items)
    ):
        raise HistoryUnavailable()
    for item in page.items:
        if (
            not isinstance(item, BotEnvelope)
            or type(item.chat_id) is not int
            or item.chat_id != chat_id
            or type(item.message_id) is not int
            or not after < item.message_id < 2**63
            or type(item.sender_id) is not int
            or not 0 < item.sender_id < 2**63
            or type(item.outgoing) is not bool
            or not isinstance(item.sent_at, datetime)
            or item.sent_at.utcoffset() is None
            or item.sent_at > end
            or item.sent_at.timestamp() < 0
        ):
            raise HistoryUnavailable()
        after = item.message_id
    return after


async def refresh_history(session, row, binding, *, end):
    """Called under the connection row lock; checkpoint and message writes share a savepoint."""
    telegram, imap = _readers.get()
    if (binding.chat_id is None and imap is None) or (binding.chat_id is not None and telegram is None):
        return "reader_required"
    if (
        getattr(get_current_user(), "id", None) != row.owner_user_id
        or require_message_permission(ActionType.CREATE) != row.tenant_id
        or history_binding(row) != binding
    ):
        raise HistoryUnavailable()
    async with session.begin_nested():
        if binding.chat_id is None:
            try:
                result = await imap.sync_connection(
                    session, connection_id=row.id, folders=binding.folders, max_messages_per_folder=PAGE_LIMIT
                )
            except ImapSyncError as exc:
                raise HistoryUnavailable() from exc
            # P15 keeps the actual per-folder watermarks in imap_sync_state.
            row.config = {**row.config, "history_cursor": {"account": binding.account_pin, "binding": binding.digest}}
            await session.flush()
            return "partial" if any(item["batch_incomplete"] for item in result["folders"]) else "refreshed"
        checkpoint = row.config.get("history_cursor", {})
        if not isinstance(checkpoint, dict):
            raise HistoryUnavailable()
        after = checkpoint.get("after", 0) if checkpoint.get("binding") == binding.digest else 0
        if type(after) is not int or not 0 <= after < 2**63:
            raise HistoryUnavailable()
        page = await telegram(
            tenant_id=row.tenant_id,
            actor_id=row.owner_user_id,
            connection_id=row.id,
            grant_id=binding.grant_id,
            account_pin=binding.account_pin,
            chat_id=binding.chat_id,
            after=after,
            limit=PAGE_LIMIT,
            end=end,
        )
        next_cursor = validate_page(page, chat_id=binding.chat_id, after=after, end=end)
        ids, truncated = bot_membership(row, binding)
        for item in page.items:
            result = await ingest_telegram_update(
                session,
                connection_id=row.id,
                update={
                    "message": {
                        "message_id": item.message_id,
                        "chat": {"id": item.chat_id},
                        "from": {"id": item.sender_id},
                        "date": int(item.sent_at.timestamp()),
                    }
                },
                direction="outbound" if item.outgoing else "inbound",
            )
            if result is None:
                raise HistoryUnavailable()
            if result.message.unavailable_at is None and result.message.id not in ids:
                ids.append(result.message.id)
        row.config = {
            **row.config,
            "history_cursor": {
                "account": binding.account_pin,
                "binding": binding.digest,
                "after": next_cursor,
                "message_ids": ids[-JOURNAL_LIMIT:],
                "truncated": truncated or len(ids) > JOURNAL_LIMIT,
            },
        }
        await session.flush()
        return "refreshed" if page.complete else "partial"
