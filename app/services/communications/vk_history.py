"""Read-only VK metadata boundary. Personal and explicitly scoped readers share this contract."""

from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy import String, cast, exists, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB

from app.models.integrations.connection import WorkspaceConnection

VK_HISTORY_METHOD = "history_metadata"
MAX_VK_HISTORY_ITEMS = 1000


class VKHistoryUnavailable(PermissionError):
    """The trusted history reader could not complete its authorized read."""


@dataclass(frozen=True)
class VKHistoryItem:
    peer_id: int
    message_id: int
    sender_id: int
    sent_at: datetime
    outgoing: bool
    read: bool = False


class VKHistoryReader(Protocol):
    async def __call__(
        self,
        *,
        tenant_id: int,
        actor_id: int,
        connection_id: int,
        grant_id: str,
        start: datetime | None,
        end: datetime,
        limit: int,
    ) -> Sequence[VKHistoryItem]:
        """Return complete metadata in the inclusive effective window, or raise VKHistoryUnavailable."""
        ...


_reader: ContextVar[VKHistoryReader | None] = ContextVar("vk_history_reader", default=None)


@contextmanager
def vk_history_reader_scope(reader: VKHistoryReader):
    """Allow a trusted runtime to provide an already authorized reader."""
    token = _reader.set(reader)
    try:
        yield
    finally:
        _reader.reset(token)


def current_vk_history_reader() -> VKHistoryReader | None:
    return _reader.get()


def vk_history_grant(connection) -> str | None:
    """Check server-owned authorization independently of OAuth or social collection."""
    if connection.provider_id != "vk" or connection.auth_method != VK_HISTORY_METHOD:
        return None
    config = connection.config
    grant = config.get("vk_history") if isinstance(config, dict) else None
    if (
        not isinstance(grant, dict)
        or grant.get("account_key") != connection.account_key
        or type(grant.get("owner_user_id")) is not int
        or grant["owner_user_id"] != connection.owner_user_id
    ):
        return None
    grant_id = grant.get("grant_id")
    try:
        if isinstance(grant_id, str) and str(UUID(grant_id)) == grant_id:
            return grant_id
    except ValueError:
        pass
    return None


def vk_history_row_scope(record_key, prefix):
    """Match saved metadata only to the same live read grant."""
    grant = cast(WorkspaceConnection.config, JSONB)["vk_history"]
    from app.models.identity.user_credential import UserCredential

    grant_id = grant["grant_id"].astext
    meta = cast(UserCredential.meta, JSONB)
    authorized = exists(
        select(UserCredential.id)
        .where(
            UserCredential.user_id == WorkspaceConnection.owner_user_id,
            UserCredential.platform == "vk",
            UserCredential.kind == "user_token",
            UserCredential.is_active.is_(True),
            cast(UserCredential.id, String) == grant["credential_id"].astext,
            meta["user_id"].astext == WorkspaceConnection.account_key,
            meta["history_epoch"].astext == grant["epoch"].astext,
            ~meta.has_key("vk_method_grants"),
            ~meta.has_key("vk_method_scopes"),
        )
        .correlate(WorkspaceConnection)
    )
    return (
        # Only the independently scoped reader can use grants without a personal binding.
        or_(~grant.has_key("credential_id") & ~grant.has_key("epoch"), authorized),
        WorkspaceConnection.provider_id == "vk",
        WorkspaceConnection.auth_method == VK_HISTORY_METHOD,
        func.jsonb_typeof(grant["account_key"]) == "string",
        grant["account_key"].astext == WorkspaceConnection.account_key,
        func.jsonb_typeof(grant["owner_user_id"]) == "number",
        grant["owner_user_id"].astext == cast(WorkspaceConnection.owner_user_id, String),
        grant_id.op("~")(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"),
        func.left(record_key, len(prefix) + 37) == func.concat(prefix, grant_id, ":"),
    )


def vk_history_envelopes(connection_id, grant_id, rows, *, start, end):
    """Validate the complete bounded response and construct metadata-only envelopes."""
    from app.services.communications.ingest import IngestMessageInput

    if not isinstance(rows, Sequence) or len(rows) > MAX_VK_HISTORY_ITEMS:
        raise VKHistoryUnavailable("vk_history_limit_or_invalid_response")
    messages = {}
    for row in rows:
        if (
            type(row) is not VKHistoryItem
            or type(row.peer_id) is not int
            or not 0 < abs(row.peer_id) <= 2**53 - 1
            or type(row.sender_id) is not int
            or not 0 < abs(row.sender_id) <= 2**53 - 1
            or type(row.message_id) is not int
            or not 0 < row.message_id <= 2**53 - 1
            or type(row.outgoing) is not bool
            or type(row.read) is not bool
            or not isinstance(row.sent_at, datetime)
            or row.sent_at.utcoffset() is None
            or row.sent_at > end
            or (start is not None and row.sent_at < start)
        ):
            raise VKHistoryUnavailable("vk_history_invalid_metadata")
        key = (row.peer_id, row.message_id)
        if key in messages and messages[key] != row:
            raise VKHistoryUnavailable("vk_history_conflicting_metadata")
        messages[key] = row
    return [
        IngestMessageInput(
            connection_id=connection_id,
            channel="vk",
            original_id=f"vk:{grant_id}:{row.peer_id}:{row.message_id}",
            direction="outbound" if row.outgoing else "inbound",
            sent_at=row.sent_at,
            sender=str(row.sender_id),
            recipient=str(row.peer_id) if row.outgoing else None,
            chat_id=f"{grant_id}:{row.peer_id}",
            original_url=f"https://vk.com/im?sel={row.peer_id}",
            is_read=row.read,
        )
        for row in sorted(messages.values(), key=lambda row: (row.sent_at, row.peer_id, row.message_id))
    ]
