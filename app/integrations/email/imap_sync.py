"""Read-only incremental IMAP header synchronization (`P15-T01`).

Key invariants:
- Metadata-only per D3 and D11: fetches only RFC 5322 headers (`From`, `To`, `Cc`,
  `Subject`, `Date`, `Message-ID`, `In-Reply-To`, `References`). Never fetches or
  persists message bodies or attachments.
- Never modifies server message flags: selects mailboxes with `readonly=True` and
  uses `BODY.PEEK[HEADER.FIELDS ...]` exclusively (`STORE` and non-PEEK `BODY[...]`
  are forbidden).
- Tracks `(uidvalidity, last_uid)` per folder in `WorkspaceConnection.config["imap_sync_state"]`.
  On `UIDVALIDITY` change, resets `last_uid` and re-scans with
  `dedupe_by_external_message_id_hash=True` so existing messages rebind their UID
  without duplicating rows or stats.
- Reuses existing `WorkspaceConnection` + `WorkspaceConnectionSecret` credentials
  per D12.
- Isolates outbound host resolution in `_resolve_imap_target` per D13 so P14-T09's
  `app.core.outbound.acquire_outbound_target` seam is wired at a single call site.
  Fixed providers use catalog hosts; custom mail uses its validated hostname.
"""

from __future__ import annotations

import asyncio
import email
import hashlib
import imaplib
import re
import ssl
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import getaddresses, parsedate_to_datetime
from typing import Any, Callable, Mapping

from sqlalchemy import select

from app.core.outbound import OutboundRefusal, StaticPolicy, acquire_outbound_target
from app.core.tenant_context import TenantContextError, current_tenant_id
from app.integrations.catalog import CATALOG_VERSION, PROVIDERS, WORKSPACE_PROVIDER_IDS
from app.integrations.catalog.task_capabilities import CAPABILITIES
from app.integrations.mail_check import _PinnedIMAP, build_xoauth2_string
from app.models.communications.message import UnifiedMessage
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.services.communications.ingest import (
    IngestMessageInput,
    extract_reference_ids,
    ingest,
    mark_message_unavailable,
)
from app.services.connections.visibility import provider_allowed
from app.utils.crypto import decrypt_secret

DEFAULT_IMAP_FOLDERS: tuple[str, ...] = ("INBOX", "Sent")
MAX_FOLDERS_PER_CONNECTION = 16
DEFAULT_BATCH_SIZE = 50
MAX_OAUTH_HEADERS_PER_FOLDER = 100
MAX_OAUTH_HEADER_BYTES = 8192
_FOLDER_NAME_RE = re.compile(r"^[\w./ -]{1,120}$")
_UID_RE = re.compile(rb"UID\s+(\d+)", re.IGNORECASE)
_FLAGS_RE = re.compile(rb"FLAGS\s+\(([^)]*)\)", re.IGNORECASE)
_UIDVALIDITY_RE = re.compile(r"UIDVALIDITY\s+(\d+)", re.IGNORECASE)

FETCH_SPEC = "(UID FLAGS BODY.PEEK[HEADER.FIELDS " "(FROM TO CC SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES)])"


class ImapSyncError(RuntimeError):
    """Safe, value-free operational error raised on IMAP sync failures."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ImapEnvelope:
    uid: int
    folder: str
    subject: str | None
    sender: str | None
    recipient: str | None
    participants: tuple[str, ...]
    sent_at: datetime
    message_id: str | None
    in_reply_to: str | None
    references: tuple[str, ...]
    is_seen: bool
    header_hash: str


def supports_header_read(conn: WorkspaceConnection) -> bool:
    capability = CAPABILITIES.get(f"{conn.provider_id}.headers.read")
    return bool(
        conn.provider_id in WORKSPACE_PROVIDER_IDS
        and conn.schema_version == CATALOG_VERSION
        and capability
        and capability.permits_method(conn.auth_method)
    )


def _header_renewal_due(conn: WorkspaceConnection, secret: WorkspaceConnectionSecret | None, now: datetime) -> bool:
    """Validate the stored Mail grant, including the issuing client only at renewal."""
    from app.integrations.oauth.service import OAuthFlowError, decode_secret_bundle
    from app.services.connections.provider_oauth import (
        REFRESH_SAFETY_WINDOW_SECONDS,
        YANDEX_MAIL_SCOPE,
        ProviderOAuthError,
        _client_credentials,
        _validate_token,
    )

    if (
        conn.provider_id != "yandex_mail"
        or conn.auth_method != "oauth2"
        or not isinstance(conn.config, dict)
        or not conn.account_key
        or conn.config.get("account_login", conn.account_key) != conn.account_key
        or secret is None
    ):
        raise ImapSyncError("secret_unavailable")
    try:
        bundle = decode_secret_bundle(secret.secret_encrypted)
        _validate_token(bundle.get("access_token"))
        expires = datetime.fromisoformat(bundle.get("expires_at"))
        scope = bundle.get("scope")
        if (
            not isinstance(scope, str)
            or expires.utcoffset() is None
            or str(bundle.get("token_type")).lower() != "bearer"
        ):
            raise ImapSyncError("secret_unavailable")
        granted = set(scope.split())
        due = expires <= now + timedelta(seconds=REFRESH_SAFETY_WINDOW_SECONDS)
        if granted != set(YANDEX_MAIL_SCOPE.split()):
            # Before T27 Mail also granted profile info and did not bind the
            # issuing client. The old access token can never be renewed here.
            if granted == {"login:email", "login:info", "mail:imap_ro"} and not bundle.get("client_id") and not due:
                return False
            raise ImapSyncError("secret_unavailable")
        if due:
            client_id, client_secret = _client_credentials(conn.provider_id)
            refresh = bundle.get("refresh_token")
            if (
                not client_id
                or not client_secret
                or bundle.get("client_id") != client_id
                or _validate_token(refresh) != refresh
            ):
                raise ImapSyncError("secret_unavailable")
        return due
    except (OAuthFlowError, ProviderOAuthError, ValueError, TypeError):
        raise ImapSyncError("secret_unavailable") from None


async def has_header_grant(session, conn: WorkspaceConnection) -> bool:
    """Check local eligibility without contacting a provider or rotating a token."""
    if not await provider_allowed(session, conn.owner_user_id, conn.provider_id, config=conn.config):
        return False
    secret = await session.get(WorkspaceConnectionSecret, conn.id)
    try:
        _header_renewal_due(conn, secret, datetime.now(timezone.utc))
    except ImapSyncError:
        return False
    return True


async def header_access_token(session, conn: WorkspaceConnection) -> str:
    """Use the caller's authorized connection lock throughout the read."""
    from app.core.database import async_session_maker
    from app.services.connections.provider_oauth import ProviderOAuthError, resolve_oauth_access_token

    if not await provider_allowed(session, conn.owner_user_id, conn.provider_id, config=conn.config):
        raise ImapSyncError("connection_unavailable")
    secret = await session.get(WorkspaceConnectionSecret, conn.id)
    now = datetime.now(timezone.utc)
    try:
        if not _header_renewal_due(conn, secret, now):
            # The same instant prevents crossing the refresh window in the outer transaction.
            return await resolve_oauth_access_token(session, conn, now=now)
        # A rotated refresh token invalidates its predecessor even when the
        # IMAP read or task checkpoint later rolls back. Only lock and commit
        # the secret here. The outer transaction already holds the account.
        async with async_session_maker() as renewal, renewal.begin():
            latest = await renewal.get(WorkspaceConnectionSecret, conn.id, with_for_update=True, populate_existing=True)
            now = datetime.now(timezone.utc)
            _header_renewal_due(conn, latest, now)
            token = await resolve_oauth_access_token(renewal, conn, now=now)
        session.expire(secret)
        return token
    except ProviderOAuthError as exc:
        code = "connection_unavailable" if exc.code == "connection_denied" else "secret_unavailable"
        raise ImapSyncError(code) from None


def _resolve_imap_target(
    provider_id: str,
    config: Mapping[str, object] | None = None,
) -> tuple[str, str]:
    """Single isolated egress resolution seam for IMAP connections (Q-19 D13 / P14-T09).

    Delegates destination authorization and DNS validation to `app.core.outbound.acquire_outbound_target`
    using `StaticPolicy((host,))`, identical to `app.integrations.mail_check`.
    """
    if provider_id not in WORKSPACE_PROVIDER_IDS:
        raise ImapSyncError("unsupported_provider")
    defaults = dict(PROVIDERS[provider_id].defaults)
    login = str((config or {}).get("account_login") or "")
    domain = login.rsplit("@", 1)[-1].lower()
    host = f"imap.{domain}" if provider_id == "custom_mail" and domain else str(defaults["imap_host"])
    port = (
        (config or {}).get("imap_port", defaults.get("imap_port", 993))
        if provider_id == "custom_mail"
        else defaults.get("imap_port", 993)
    )
    if type(port) is not int or not 1 <= port <= 65535:
        raise ImapSyncError("invalid_configuration")
    try:
        target = acquire_outbound_target(host, port, policy=StaticPolicy((host,)))
    except OutboundRefusal as refusal:
        if isinstance(refusal.__cause__, OSError):
            raise ImapSyncError("connection_failed") from refusal
        raise ImapSyncError("unsafe_address") from refusal
    return target.host, str(target.addresses[0])


def _open_pinned_imap_client(
    provider_id: str,
    login: str,
    password: str,
    config: Mapping[str, object] | None = None,
    auth_method: str = "app_password",
) -> _PinnedIMAP:
    """Open an authenticated, IP-pinned TLS IMAP client using P12-T08 rules."""
    # Only the custom profile accepts account-specific routing options.
    host, address = (
        _resolve_imap_target(provider_id, config) if provider_id == "custom_mail" else _resolve_imap_target(provider_id)
    )
    defaults = dict(PROVIDERS[provider_id].defaults)
    port = (
        (config or {}).get("imap_port", defaults.get("imap_port", 993))
        if provider_id == "custom_mail"
        else defaults.get("imap_port", 993)
    )
    client: _PinnedIMAP | None = None
    try:
        client = _PinnedIMAP(host, address) if port == 993 else _PinnedIMAP(host, address, port)
        if auth_method == "oauth2":
            xoauth2 = build_xoauth2_string(login, password)
            # An error challenge must receive an empty response, never a second copy of the token.
            status, _ = client.authenticate("XOAUTH2", lambda challenge: b"" if challenge else xoauth2)
            if status != "OK":
                raise imaplib.IMAP4.error("authentication_failed")
        else:
            auth_login = (
                login.split("@", 1)[0]
                if provider_id == "yandex_mail" and login.lower().endswith("@yandex.ru")
                else login
            )
            client.login(auth_login, password)
        return client
    except ssl.SSLError:
        if client is not None:
            _close_imap_client(client)
        raise ImapSyncError("tls_failed") from None
    except imaplib.IMAP4.abort:
        if client is not None:
            _close_imap_client(client)
        raise ImapSyncError("service_unavailable") from None
    except imaplib.IMAP4.error:
        if client is not None:
            _close_imap_client(client)
        raise ImapSyncError("authentication_failed") from None
    except (OSError, ValueError, UnicodeError):
        if client is not None:
            _close_imap_client(client)
        raise ImapSyncError("connection_failed") from None


def _close_imap_client(client: Any) -> None:
    try:
        client.shutdown()
    except Exception:  # noqa: BLE001
        pass


def _decode_mime_header(raw_value: str | None) -> str | None:
    if not raw_value:
        return None
    try:
        decoded = str(make_header(decode_header(raw_value))).strip()
        return decoded or None
    except Exception:  # noqa: BLE001
        return raw_value.strip() or None


def _format_address_list(raw_values: list[str]) -> tuple[str | None, tuple[str, ...]]:
    parsed = getaddresses(raw_values)
    formatted: list[str] = []
    addresses_only: list[str] = []
    for real_name, addr in parsed:
        clean_addr = (addr or "").strip()
        clean_name = _decode_mime_header(real_name) if real_name else None
        if clean_addr:
            addresses_only.append(clean_addr)
            if clean_name and clean_name != clean_addr:
                formatted.append(f"{clean_name} <{clean_addr}>")
            else:
                formatted.append(clean_addr)
    primary = formatted[0] if formatted else None
    return primary, tuple(dict.fromkeys(addresses_only))


def parse_raw_header_block(
    *,
    uid: int,
    folder: str,
    header_bytes: bytes,
    flags_bytes: bytes = b"",
    fallback_now: datetime | None = None,
) -> ImapEnvelope:
    """Parse raw RFC 5322 header bytes fetched via `BODY.PEEK[HEADER.FIELDS ...]`."""
    msg = email.message_from_bytes(header_bytes)
    subject = _decode_mime_header(msg.get("Subject"))
    sender_str, sender_addrs = _format_address_list(msg.get_all("From", []))
    to_str, to_addrs = _format_address_list(msg.get_all("To", []))
    _, cc_addrs = _format_address_list(msg.get_all("Cc", []))

    participants = tuple(dict.fromkeys([*sender_addrs, *to_addrs, *cc_addrs]))
    raw_date = msg.get("Date")
    sent_at: datetime | None = None
    if raw_date:
        try:
            parsed_dt = parsedate_to_datetime(raw_date)
            if parsed_dt is not None:
                sent_at = parsed_dt if parsed_dt.tzinfo is not None else parsed_dt.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError, IndexError):
            sent_at = None
    if sent_at is None:
        sent_at = fallback_now or datetime.now(timezone.utc)

    message_id = _decode_mime_header(msg.get("Message-ID"))
    in_reply_to = _decode_mime_header(msg.get("In-Reply-To"))
    raw_refs = msg.get_all("References", [])
    references = extract_reference_ids(" ".join(raw_refs)) if raw_refs else ()
    is_seen = b"\\Seen" in flags_bytes or b"\\seen" in flags_bytes.lower()
    header_hash = f"sha256:{hashlib.sha256(header_bytes).hexdigest()}"

    return ImapEnvelope(
        uid=uid,
        folder=folder,
        subject=subject,
        sender=sender_str,
        recipient=to_str,
        participants=participants,
        sent_at=sent_at,
        message_id=message_id,
        in_reply_to=in_reply_to,
        references=references,
        is_seen=is_seen,
        header_hash=header_hash,
    )


def validate_folder_list(folders: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    if not folders:
        return DEFAULT_IMAP_FOLDERS
    cleaned: list[str] = []
    for folder in folders:
        if not isinstance(folder, str):
            raise ValueError("Invalid IMAP folder name")
        name = folder.strip()
        if not name or not _FOLDER_NAME_RE.fullmatch(name):
            raise ValueError("Invalid IMAP folder name")
        if name not in cleaned:
            cleaned.append(name)
    if not cleaned or len(cleaned) > MAX_FOLDERS_PER_CONNECTION:
        raise ValueError("Invalid IMAP folder selection count")
    return tuple(cleaned)


def get_imap_folders(connection: WorkspaceConnection) -> tuple[str, ...]:
    config = connection.config if isinstance(connection.config, dict) else {}
    raw = config.get("imap_folders")
    if isinstance(raw, (list, tuple)) and raw:
        try:
            return validate_folder_list(raw)
        except ValueError:
            pass
    if "imap_folders" in config and getattr(connection, "auth_method", None) == "oauth2":
        # A damaged explicit selection must not silently widen to the defaults.
        return ()
    return DEFAULT_IMAP_FOLDERS


async def configure_imap_folders(
    session,
    *,
    connection_id: int,
    folders: list[str] | tuple[str, ...],
) -> tuple[str, ...]:
    """Persist selected IMAP folders in non-secret `WorkspaceConnection.config`."""
    tenant_id = current_tenant_id()
    if type(tenant_id) is not int or tenant_id <= 0:
        raise TenantContextError("IMAP folder configuration requires a selected workspace")
    validated = validate_folder_list(folders)
    conn = (
        await session.execute(
            select(WorkspaceConnection).where(
                WorkspaceConnection.tenant_id == tenant_id,
                WorkspaceConnection.id == connection_id,
            )
        )
    ).scalar_one_or_none()
    if conn is None:
        raise ImapSyncError("connection_unavailable")
    if not await provider_allowed(session, conn.owner_user_id, conn.provider_id, config=conn.config):
        raise ImapSyncError("connection_unavailable")
    if conn.auth_method == "oauth2":
        await _authorize_oauth_mailbox(session, tenant_id, conn, write=True)
    updated_config = dict(conn.config) if isinstance(conn.config, dict) else {}
    updated_config["imap_folders"] = list(validated)
    conn.config = updated_config
    await session.flush()
    return validated


def _extract_uidvalidity(client: Any, select_data: list[Any] | None) -> int:
    resp = getattr(client, "untagged_responses", {}) or {}
    uv_items = resp.get("UIDVALIDITY") or resp.get(b"UIDVALIDITY")
    if uv_items:
        last_item = uv_items[-1]
        text_val = last_item.decode("ascii", errors="ignore") if isinstance(last_item, bytes) else str(last_item)
        if text_val.strip().isdigit():
            return int(text_val.strip())
    for item in select_data or []:
        text_val = item.decode("ascii", errors="ignore") if isinstance(item, bytes) else str(item)
        match = _UIDVALIDITY_RE.search(text_val)
        if match:
            return int(match.group(1))
    return 1


def _fetch_folder_batches_sync(
    client: Any,
    *,
    folder: str,
    stored_uidvalidity: int | None,
    last_uid: int,
    batch_size: int = DEFAULT_BATCH_SIZE,
    reset_pending: bool = False,
    max_messages: int | None = None,
    max_header_bytes: int | None = None,
) -> tuple[int, bool, list[tuple[list[ImapEnvelope], int]], set[int], bool]:
    """Read-only folder UID scan using `BODY.PEEK` only.

    Returns `(current_uidvalidity, uidvalidity_reset, successful_batches, present_uids, all_batches_ok)`
    where each entry in `successful_batches` is `(batch_envelopes, max_candidate_uid)`.
    """
    if "BODY.PEEK[" not in FETCH_SPEC:
        raise ImapSyncError("non_peek_fetch_forbidden")

    # Probe one additional byte so oversized headers cannot be mistaken for
    # complete metadata and advance the cursor past the rejected message.
    fetch_spec = FETCH_SPEC if max_header_bytes is None else f"{FETCH_SPEC[:-1]}<0.{max_header_bytes + 1}>)"
    status, select_data = client.select(folder, readonly=True)
    if status != "OK":
        raise ImapSyncError("folder_unavailable")

    current_uidvalidity = _extract_uidvalidity(client, select_data)
    uidvalidity_reset = bool(
        reset_pending or (stored_uidvalidity is not None and stored_uidvalidity != current_uidvalidity)
    )
    # A bounded rescan continues the validated prefix of the *same* UIDVALIDITY only.
    changed = stored_uidvalidity is not None and stored_uidvalidity != current_uidvalidity
    effective_last_uid = 0 if changed or (reset_pending and max_messages is None) else max(0, int(last_uid))

    status, search_data = client.uid("SEARCH", None, "UID 1:*")
    if status != "OK":
        return current_uidvalidity, uidvalidity_reset, [], set(), False
    # An OK answer with no data is not evidence that the folder is empty (B-14): the scan is
    # incomplete, so the expunge check must not treat the stored backlog as deleted.
    if not search_data or not search_data[0] or not isinstance(search_data[0], (bytes, str)):
        return current_uidvalidity, uidvalidity_reset, [], set(), False

    raw_uids = search_data[0].split()
    if not raw_uids or any(not u.isascii() or not u.isdigit() or len(u) > 10 or int(u) < 1 for u in raw_uids):
        return current_uidvalidity, uidvalidity_reset, [], set(), False
    present_uids = {int(u) for u in raw_uids}
    candidate_uids = sorted(u for u in present_uids if u > effective_last_uid)
    if not candidate_uids:
        return current_uidvalidity, uidvalidity_reset, [], present_uids, True

    successful_batches: list[tuple[list[ImapEnvelope], int]] = []
    all_batches_ok = max_messages is None or len(candidate_uids) <= max_messages
    candidate_uids = candidate_uids[:max_messages]

    for idx in range(0, len(candidate_uids), batch_size):
        batch = candidate_uids[idx : idx + batch_size]
        uid_set = ",".join(str(u) for u in batch)
        fetch_status, fetch_data = client.uid("FETCH", uid_set, fetch_spec)
        if fetch_status != "OK" or not fetch_data:
            if idx == 0:
                raise ImapSyncError("fetch_failed")
            all_batches_ok = False
            break

        batch_envelopes: list[ImapEnvelope] = []
        batch_ok = True
        for item in fetch_data:
            if item is None:
                continue
            if isinstance(item, (bytes, str)):
                stripped = item.strip()
                if stripped in (b")", b"", ")", ""):
                    continue
                batch_ok = False
                break
            if not isinstance(item, tuple) or len(item) < 2:
                batch_ok = False
                break
            if max_header_bytes is not None and (
                len(batch_envelopes) >= len(batch) or not isinstance(item[1], bytes) or len(item[1]) > max_header_bytes
            ):
                raise ImapSyncError("invalid_header_response")
            meta_bytes = item[0] if isinstance(item[0], bytes) else str(item[0]).encode("utf-8")
            header_bytes = item[1] if isinstance(item[1], bytes) else str(item[1]).encode("utf-8")
            uid_match = _UID_RE.search(meta_bytes)
            if not uid_match:
                batch_ok = False
                break
            msg_uid = int(uid_match.group(1))
            if max_header_bytes is not None and msg_uid not in batch:
                raise ImapSyncError("invalid_header_response")
            if msg_uid <= effective_last_uid:
                continue
            flags_match = _FLAGS_RE.search(meta_bytes)
            flags_bytes = flags_match.group(1) if flags_match else b""
            batch_envelopes.append(
                parse_raw_header_block(
                    uid=msg_uid,
                    folder=folder,
                    header_bytes=header_bytes,
                    flags_bytes=flags_bytes,
                )
            )

        if not batch_ok or sorted(env.uid for env in batch_envelopes) != batch:
            all_batches_ok = False
            break

        batch_envelopes.sort(key=lambda e: e.uid)
        successful_batches.append((batch_envelopes, max(batch)))

    return current_uidvalidity, uidvalidity_reset, successful_batches, present_uids, all_batches_ok


def _fetch_folder_envelopes_sync(
    client: Any,
    *,
    folder: str,
    stored_uidvalidity: int | None,
    last_uid: int,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> tuple[int, bool, list[ImapEnvelope]]:
    """Read-only folder UID scan using `BODY.PEEK` only. Never alters server flags."""
    current_uv, uv_reset, batches, _, _ = _fetch_folder_batches_sync(
        client,
        folder=folder,
        stored_uidvalidity=stored_uidvalidity,
        last_uid=last_uid,
        batch_size=batch_size,
    )
    envelopes = [env for batch_envs, _ in batches for env in batch_envs]
    envelopes.sort(key=lambda e: e.uid)
    return current_uv, uv_reset, envelopes


SENT_FOLDER_NAMES: tuple[str, ...] = ("sent", "отправленные", "sent items", "sent messages")


def infer_direction(*, folder: str, account_email: str, sender: str | None) -> str:
    """Classify a message by its folder and author, exactly like the incremental sync.

    A live header read and a later full sync must agree on direction for the same
    message: a sent folder or a message written by the owner account is outbound.
    The same rule is reused by ``_infer_direction_and_contact_email`` below.
    """
    folder_lower = folder.strip().lower()
    norm_account = account_email.strip().lower()
    sender_addrs = [addr.lower() for _, addr in getaddresses([sender or ""]) if addr]
    if folder_lower in SENT_FOLDER_NAMES or (norm_account and norm_account in sender_addrs):
        return "outbound"
    return "inbound"


def _infer_direction_and_contact_email(
    *,
    folder: str,
    account_email: str,
    envelope: ImapEnvelope,
) -> tuple[str, str | None, str | None]:
    if infer_direction(folder=folder, account_email=account_email, sender=envelope.sender) == "outbound":
        direction = "outbound"
        parsed_to = getaddresses([envelope.recipient or ""])
        if parsed_to and parsed_to[0][1]:
            disp, addr = parsed_to[0]
            return direction, addr.strip(), (disp.strip() or None)
        return direction, None, None

    direction = "inbound"
    parsed_from = getaddresses([envelope.sender or ""])
    if parsed_from and parsed_from[0][1]:
        disp, addr = parsed_from[0]
        return direction, addr.strip(), (disp.strip() or None)
    return direction, None, None


async def _authorize_oauth_mailbox(session, tenant_id: int, conn: WorkspaceConnection, *, write=False) -> None:
    from app.models.managers.workspace_connection_manager import _authorize

    if not supports_header_read(conn) or not conn.is_active or conn.state != "verified":
        raise ImapSyncError("connection_unavailable")
    try:
        await _authorize(session, tenant_id, conn.owner_user_id, write=write, require_source_view=True)
    except PermissionError:
        raise ImapSyncError("connection_unavailable") from None


class ImapSyncService:
    """Incremental read-only IMAP folder synchronizer feeding P15-T02 `ingest()`."""

    def __init__(
        self,
        *,
        client_factory: Callable[[str, str, str], Any] = _open_pinned_imap_client,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ):
        self._client_factory = client_factory
        self._batch_size = batch_size

    async def sync_connection(
        self,
        session,
        *,
        connection_id: int,
        folders: tuple[str, ...] | None = None,
        max_messages_per_folder: int | None = None,
    ) -> dict[str, Any]:
        tenant_id = current_tenant_id()
        if type(tenant_id) is not int or tenant_id <= 0:
            raise TenantContextError("IMAP sync requires an explicit workspace scope")

        if max_messages_per_folder is not None and (
            type(max_messages_per_folder) is not int or not 1 <= max_messages_per_folder <= 1000
        ):
            raise ImapSyncError("invalid_history_limit")
        conn = (
            await session.execute(
                select(WorkspaceConnection)
                .where(
                    WorkspaceConnection.tenant_id == tenant_id,
                    WorkspaceConnection.id == connection_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if conn is None or not conn.is_active or conn.state == "disabled":
            raise ImapSyncError("connection_unavailable")
        if not supports_header_read(conn):
            raise ImapSyncError("unsupported_provider")
        if not await provider_allowed(session, conn.owner_user_id, conn.provider_id, config=conn.config):
            raise ImapSyncError("connection_unavailable")

        config = dict(conn.config) if isinstance(conn.config, dict) else {}
        account_login = str(config.get("account_login") or conn.account_key)
        selected_folders = validate_folder_list(folders) if folders is not None else get_imap_folders(conn)
        max_header_bytes = None
        if conn.auth_method == "oauth2":
            await _authorize_oauth_mailbox(session, tenant_id, conn)
            max_header_bytes = MAX_OAUTH_HEADER_BYTES
            max_messages_per_folder = min(
                max_messages_per_folder or MAX_OAUTH_HEADERS_PER_FOLDER, MAX_OAUTH_HEADERS_PER_FOLDER
            )
            if not selected_folders or not set(selected_folders).issubset(get_imap_folders(conn)):
                raise ImapSyncError("connection_unavailable")
            try:
                password = await header_access_token(session, conn)
            except ImapSyncError as exc:
                if exc.code == "connection_unavailable":
                    raise
                password = ""
        else:
            secret_row = (
                await session.execute(
                    select(WorkspaceConnectionSecret).where(WorkspaceConnectionSecret.connection_id == conn.id)
                )
            ).scalar_one_or_none()
            try:
                password = decrypt_secret(secret_row.secret_encrypted) if secret_row else ""
            except (ValueError, RuntimeError):
                password = ""
        if not password:
            conn.state = "reauth"
            conn.check_code = "secret_unavailable"
            await session.flush()
            raise ImapSyncError("secret_unavailable")

        sync_state: dict[str, Any] = dict(config.get("imap_sync_state") or {})

        def _poll_all_folders() -> dict[str, tuple[int, bool, list[tuple[list[ImapEnvelope], int]], set[int], bool]]:
            if getattr(self._client_factory, "__name__", "") == "_open_pinned_imap_client":
                client = self._client_factory(conn.provider_id, account_login, password, config, conn.auth_method)
            else:
                # Keep the small three-argument test seam compatible with callers
                # that provide an in-memory IMAP fake.
                client = self._client_factory(conn.provider_id, account_login, password)
            try:
                out: dict[str, tuple[int, bool, list[tuple[list[ImapEnvelope], int]], set[int], bool]] = {}
                for folder in selected_folders:
                    folder_state = sync_state.get(folder) if isinstance(sync_state.get(folder), dict) else {}
                    stored_uv = folder_state.get("uidvalidity")
                    stored_last_uid = int(folder_state.get("last_uid") or 0)
                    reset_pending = bool(folder_state.get("uidvalidity_reset_pending", False))
                    out[folder] = _fetch_folder_batches_sync(
                        client,
                        folder=folder,
                        stored_uidvalidity=int(stored_uv) if isinstance(stored_uv, int) else None,
                        last_uid=stored_last_uid,
                        batch_size=self._batch_size,
                        reset_pending=reset_pending,
                        max_messages=max_messages_per_folder,
                        max_header_bytes=max_header_bytes,
                    )
                return out
            finally:
                _close_imap_client(client)

        folder_batches = await asyncio.to_thread(_poll_all_folders)

        folder_summaries: list[dict[str, Any]] = []
        total_created = 0
        total_rebound = 0
        total_unavailable = 0

        for folder in selected_folders:
            current_uv, uv_reset, successful_batches, present_uids, all_batches_ok = folder_batches[folder]
            folder_state = dict(sync_state.get(folder) or {}) if isinstance(sync_state.get(folder), dict) else {}
            highest_uid = int(folder_state.get("last_uid") or 0)
            if uv_reset and (max_messages_per_folder is None or current_uv != folder_state.get("uidvalidity")):
                highest_uid = 0
            created_count = 0
            rebound_count = 0
            fetched_count = 0
            unavailable_count = 0

            for batch_envelopes, batch_max_uid in successful_batches:
                for env in batch_envelopes:
                    fetched_count += 1
                    direction, contact_email, contact_name = _infer_direction_and_contact_email(
                        folder=folder,
                        account_email=account_login,
                        envelope=env,
                    )
                    result = await ingest(
                        session,
                        IngestMessageInput(
                            connection_id=conn.id,
                            channel="email",
                            original_id=f"{folder}:{current_uv}:{env.uid}",
                            direction=direction,
                            sent_at=env.sent_at,
                            received_at=datetime.now(timezone.utc),
                            subject=env.subject,
                            sender=envelope_addr_or_default(
                                env.sender, account_login if direction == "outbound" else None
                            ),
                            recipient=envelope_addr_or_default(
                                env.recipient, account_login if direction == "inbound" else None
                            ),
                            participants=env.participants,
                            content_hash=env.header_hash,
                            external_message_id=env.message_id,
                            in_reply_to=env.in_reply_to,
                            references=env.references,
                            contact_identity_kind="email" if contact_email else None,
                            contact_identity_value=contact_email,
                            contact_display_name=contact_name,
                            is_read=env.is_seen or direction == "outbound",
                            dedupe_by_external_message_id_hash=uv_reset,
                        ),
                    )
                    if result.created:
                        created_count += 1
                        total_created += 1
                    if result.uid_rebound:
                        rebound_count += 1
                        total_rebound += 1

                if batch_max_uid > highest_uid:
                    highest_uid = batch_max_uid

                # Persist per-batch cursor progress (N-1)
                sync_state[folder] = {
                    "uidvalidity": current_uv,
                    "last_uid": highest_uid,
                    "last_synced_at": datetime.now(timezone.utc).isoformat(),
                    **({"uidvalidity_reset_pending": True} if (uv_reset and not all_batches_ok) else {}),
                }
                config["imap_sync_state"] = dict(sync_state)
                conn.config = dict(config)
                await session.flush()

            rescan_needed = uv_reset and not all_batches_ok
            sync_state[folder] = {
                "uidvalidity": current_uv,
                # A partial scan cannot move the cursor past messages it never read (N-1).
                "last_uid": 0 if rescan_needed and max_messages_per_folder is None else highest_uid,
                "last_synced_at": datetime.now(timezone.utc).isoformat(),
                **({"uidvalidity_reset_pending": True} if rescan_needed else {}),
            }

            # Detect messages expunged from this folder on the IMAP server (B-6)
            stored_messages = (
                (
                    await session.execute(
                        select(UnifiedMessage).where(
                            UnifiedMessage.tenant_id == tenant_id,
                            UnifiedMessage.connection_id == conn.id,
                            UnifiedMessage.channel == "email",
                        )
                    )
                )
                .scalars()
                .all()
            )
            folder_prefix = f"{folder}:"
            for stored_msg in stored_messages:
                if stored_msg.unavailable_at is not None:
                    continue
                orig = str(stored_msg.original_id or "")
                if not orig.startswith(folder_prefix):
                    continue
                parts = orig.split(":", 2)
                if len(parts) != 3 or not parts[2].isdigit():
                    continue
                msg_uv_str, msg_uid = parts[1], int(parts[2])
                # Only one exact, complete scan can prove a message is gone (B-14).
                is_expunged_in_current_uv = (
                    all_batches_ok
                    and present_uids
                    and msg_uv_str == str(current_uv)
                    and msg_uid <= highest_uid
                    and msg_uid not in present_uids
                )
                is_missing_after_reset = uv_reset and all_batches_ok and msg_uv_str != str(current_uv)
                if is_expunged_in_current_uv or is_missing_after_reset:
                    marked = await mark_message_unavailable(
                        session,
                        connection_id=conn.id,
                        channel="email",
                        original_id=orig,
                    )
                    if marked:
                        unavailable_count += 1
                        total_unavailable += 1

            folder_summaries.append(
                {
                    "folder": folder,
                    "uidvalidity": current_uv,
                    "uidvalidity_reset": uv_reset,
                    "last_uid": highest_uid,
                    "fetched": fetched_count,
                    "created": created_count,
                    "uid_rebound": rebound_count,
                    "marked_unavailable": unavailable_count,
                    "batch_incomplete": not all_batches_ok,
                }
            )

        # A per-run selection must never replace the account-wide folder policy.
        config["imap_sync_state"] = sync_state
        conn.config = config
        conn.state = "verified"
        conn.check_code = "imap_authenticated"
        conn.checked_at = datetime.now(timezone.utc)
        await session.flush()

        return {
            "connection_id": conn.id,
            "provider_id": conn.provider_id,
            "folders": folder_summaries,
            "total_created": total_created,
            "total_uid_rebound": total_rebound,
            "total_marked_unavailable": total_unavailable,
        }


def envelope_addr_or_default(value: str | None, fallback: str | None) -> str | None:
    if value and value.strip():
        return value.strip()
    return fallback


imap_sync_service = ImapSyncService()
