"""Bounded read model for individually linked P15 conversations. No transcript or send capability."""

from __future__ import annotations

import base64
import hmac
import json
from datetime import datetime
from email.utils import getaddresses
from itertools import batched, groupby
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import and_, case, func, or_, select, tuple_
from sqlalchemy.orm import load_only

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.pii import PIIError
from app.integrations.catalog import WORKSPACE_PROVIDER_IDS
from app.models.communications.message import COMMUNICATION_CHANNELS, MessageThread, UnifiedMessage
from app.models.contacts.core import Contact, ContactIdentity
from app.models.integrations.connection import WorkspaceConnection
from app.models.managers.contact_manager import ContactUnavailable, require_contact_permission
from app.models.managers.unified_message_manager import require_message_permission
from app.services.communications.history_intake import HistoryUnavailable, bot_membership, history_binding
from app.services.contacts.audience import workspace_contact_predicate
from app.services.contacts.identity import identity_index
from app.services.task_source_eligibility import eligible_connection
from app.services.workspace.task_surface import actor_identity
from app.types import ActionType


def _codec(scope):
    # The scan boundary can be a filtered-out row. Never expose its ID or timestamp.
    context = b"contact-timeline-v1:" + json.dumps(scope, separators=(",", ":")).encode()
    return Fernet(base64.urlsafe_b64encode(hmac.digest(settings.SECRET_KEY.encode(), context, "sha256")))


def pack_cursor(scope, anchor):
    sent_at, mid = anchor
    return _codec(scope).encrypt(json.dumps([sent_at.isoformat(), mid]).encode()).decode()


def unpack_cursor(scope, token):
    if not isinstance(token, str) or not 1 <= len(token) <= 512:
        raise ValueError("invalid_cursor")
    try:
        sent, mid = json.loads(_codec(scope).decrypt(token.encode(), ttl=86400))
        return datetime.fromisoformat(sent), mid
    except (InvalidToken, ValueError, TypeError):
        raise ValueError("invalid_cursor") from None


def counterpart(msg, thread, account):
    """Match the actual peer, not the thread title or the last person to speak in a group."""
    if not isinstance(account.config, dict):
        return None
    try:
        binding = history_binding(account)
        if (
            msg.channel == "email"
            and account.provider_id in WORKSPACE_PROVIDER_IDS
            and account.auth_method == "app_password"
        ):
            if binding:
                # Match the complete mailbox name even when it contains a delimiter.
                parts = msg.original_id.rsplit(":", 2)
                if len(parts) != 3 or parts[0] not in binding.folders or not all(p.isdecimal() for p in parts[1:]):
                    return None
            value = msg.sender_encrypted if msg.direction == "inbound" else msg.recipient_encrypted
            addresses = getaddresses([value or ""])
            if len(addresses) != 1 or not addresses[0][1]:
                return None
            opposite = msg.recipient_encrypted if msg.direction == "inbound" else msg.sender_encrypted
            if opposite and len(getaddresses([opposite])) != 1:
                return None
            participants = getaddresses(thread.participants)
            if any(not email for _, email in participants) or len({email.casefold() for _, email in participants}) > 2:
                return None
            return account.id, "email", identity_index("email", addresses[0][1])
        if (
            msg.channel == "telegram"
            and account.provider_id == "telegram"
            and account.auth_method == "bot_token"
            and not account.config.get("personal_telegram")
            and account.config.get("connector_mode") != "personal"
        ):
            peer, sep, number = msg.original_id.partition(":")
            if (
                not sep
                or not number.isdecimal()
                or not peer.isascii()
                or not peer.isdigit()
                or int(peer) <= 0
                or thread.thread_key != f"telegram:chat:{peer}"
            ):
                return None
            if binding and (binding.chat_id != int(peer) or msg.id not in bot_membership(account, binding)[0]):
                return None
            return account.id, "telegram_id", identity_index("telegram_id", peer)
    except (HistoryUnavailable, PIIError, TypeError, ValueError):
        return None
    return None


def _candidates(tenant, actor):
    # Verify both sides of the thread join; a contact ID alone is not origin evidence.
    m, t, a = UnifiedMessage, MessageThread, WorkspaceConnection
    return (
        select(m, t, a)
        .select_from(m)
        .join(
            t,
            and_(
                t.tenant_id == m.tenant_id,
                t.id == m.thread_id,
                t.contact_id == m.contact_id,
                t.connection_id == m.connection_id,
                t.channel == m.channel,
            ),
        )
        .join(a, and_(a.tenant_id == m.tenant_id, a.id == m.connection_id))
        .join(Contact, and_(Contact.tenant_id == m.tenant_id, Contact.id == m.contact_id))
        .where(
            m.tenant_id == tenant,
            m.is_hidden.is_(False),
            Contact.merged_into_id.is_(None),
            *eligible_connection(tenant, actor),
        )
        .execution_options(populate_existing=True)
    )


async def _linked(session, tenant, rows):
    """Exactly one account-specific identity; don't fall back to a name or an unbound identity."""
    peers = {msg.id: counterpart(msg, thread, account) for msg, thread, account in rows}
    keys = {key for key in peers.values() if key}
    if not keys:
        return []
    i = ContactIdentity
    # A manually entered address is independent of an account-bound peer.
    # Unknown provenance, verified and provider-derived identities still veto.
    manual = (
        select(Contact.id)
        .where(
            Contact.tenant_id == tenant,
            Contact.id == i.contact_id,
            Contact.merged_into_id.is_(None),
            workspace_contact_predicate(),
        )
        .correlate(i)
        .exists()
    )
    identities = (
        await session.execute(
            select(i.connection_id, i.kind, i.blind_index, i.contact_id).where(
                i.tenant_id == tenant,
                or_(
                    tuple_(i.connection_id, i.kind, i.blind_index).in_(list(keys)),
                    and_(
                        i.connection_id.is_(None),
                        tuple_(i.kind, i.blind_index).in_([(k, v) for _, k, v in keys]),
                        or_(
                            i.kind.not_in(("email", "phone")),
                            i.verified.is_not(False),
                            i.source_native_id_encrypted.is_not(None),
                            ~manual,
                        ),
                    ),
                ),
            )
        )
    ).all()
    # Both indexes are unique by tenant/key; conflicting generic identities are ambiguous.
    owners = {(cid, kind, digest): owner for cid, kind, digest, owner in identities}
    return [
        (msg, thread, account)
        for msg, thread, account in rows
        if (key := peers[msg.id])
        and owners.get(key) == msg.contact_id
        and owners.get((None, *key[1:]), msg.contact_id) == msg.contact_id
    ]


def _project(msg, account):
    from app.services.communications.inbox import _message_dict

    item = _message_dict(msg)
    # Private IMAP locators and arbitrary provider-supplied URLs are not browser links.
    original = item["original_url"]
    try:
        url = urlsplit(original or "")
        if url.scheme != "https" or url.netloc not in {"mail.google.com", "mail.yandex.ru", "e.mail.ru", "t.me"}:
            original = None
    except ValueError:
        original = None
    item.update(
        provider_id=account.provider_id,
        account_label=account.label,
        original_url=original,
        thread_href=f"/web/communications?thread_id={msg.thread_id}#message-{msg.id}",
    )
    return item


async def _actor(session):
    require_message_permission(ActionType.VIEW)
    require_contact_permission(ActionType.VIEW)
    tenant, actor, role = await actor_identity(session, "unifiedmessage")

    if ("contact", ActionType.VIEW) not in workspace_grants(role):
        raise PermissionError("Contact access denied")
    return tenant, actor


def _directory_cursor(scope, anchor):
    return _codec(scope).encrypt(json.dumps(anchor).encode()).decode()


def _directory_anchor(scope, cursor):
    if not isinstance(cursor, str) or not 1 <= len(cursor) <= 512:
        raise ValueError("invalid_cursor")
    try:
        anchor = json.loads(_codec(scope).decrypt(cursor.encode(), ttl=86400))
        if type(anchor) is int and anchor > 0:
            return anchor
        if isinstance(anchor, list) and len(anchor) == 2 and all(type(x) is int and x > 0 for x in anchor):
            return tuple(anchor)
        raise ValueError("invalid_cursor")
    except (InvalidToken, TypeError, ValueError):
        raise ValueError("invalid_cursor") from None


def _peer_label(msg):
    # This value comes only from the exact admitted message, not the shared/merged
    # contact's label or agent cache. Do not trust a display name in a mail header.
    if msg.channel == "email":
        header = msg.sender_encrypted if msg.direction == "inbound" else msg.recipient_encrypted
        return getaddresses([header or ""])[0][1][:320]
    return "Telegram · " + msg.original_id.partition(":")[0]


async def _personal_witnesses(session, tenant, base, batch):
    """Find the newest admitted message per contact, continuing past filtered windows."""
    m = UnifiedMessage
    matches = {}
    before = {}
    pending = batch
    window = 100
    # Bound work under the membership locks. The directory cursor resumes the
    # first unresolved contact before exposing any lower-ranked matches.
    for _ in range(2):
        remaining = base.where(m.contact_id.in_(pending))
        if before:
            remaining = remaining.where(m.id < case(before, value=m.contact_id))
        ranked = remaining.with_only_columns(
            m.id,
            func.row_number().over(partition_by=m.contact_id, order_by=m.id.desc()).label("witness_rank"),
            maintain_column_froms=True,
        ).subquery()
        candidates = (
            base.join(ranked, ranked.c.id == m.id)
            .where(ranked.c.witness_rank <= window)
            .order_by(m.contact_id.desc(), m.id.desc())
            .options(
                load_only(
                    m.id, m.contact_id, m.channel, m.direction, m.sender_encrypted, m.recipient_encrypted, m.original_id
                ),
                load_only(MessageThread.thread_key, MessageThread.participants_encrypted),
            )
        )
        rows = (await session.execute(candidates)).all()
        for msg, _, account in await _linked(session, tenant, rows):
            matches.setdefault(msg.contact_id, (msg, account))

        # Only a full, unresolved window can have older evidence. Each contact
        # advances independently because message IDs from different peers interleave.
        before = {}
        for cid, group in groupby(rows, key=lambda row: row[0].contact_id):
            if cid not in matches:
                messages = list(group)
                if len(messages) == window:
                    before[cid] = messages[-1][0].id
        if not before:
            break
        pending = tuple(before)
    return matches, before


def _start_cursor(tenant, actor, contact_id, message_id):
    scope = ("personal-contact-start-v1", tenant, actor, contact_id)
    return "w." + _directory_cursor(scope, message_id)


async def personal_contact_page(session, *, limit=50, cursor=None):
    tenant, actor = await _actor(session)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("invalid_page")
    scope = ("personal-contact-directory-v1", tenant, actor)
    anchor = _directory_anchor(scope, cursor) if cursor is not None else None
    m = UnifiedMessage
    base = _candidates(tenant, actor)
    resume_id = None
    if isinstance(anchor, tuple):
        resume_id, mid = anchor
        base = base.where(or_(m.contact_id < resume_id, and_(m.contact_id == resume_id, m.id < mid)))
    elif anchor is not None:
        base = base.where(m.contact_id < anchor)
    window = min(100, max(32, 2 * limit))
    ids_stmt = (
        base.with_only_columns(m.contact_id, maintain_column_froms=True)
        .distinct()
        .order_by(m.contact_id.desc())
        .limit(window + 1)
    )
    candidate_ids = list((await session.scalars(ids_stmt)).all())
    selected = candidate_ids[:window]
    if not selected:
        return {"items": [], "next_cursor": None}

    by_contact = {}
    boundary = None
    # At most 1,000 peers per identity lookup. Five binds per peer stay below
    # asyncpg's 32,767-argument limit even if every candidate has a distinct key.
    for batch in batched(selected, 10):
        matches, unresolved = await _personal_witnesses(session, tenant, base, batch)
        # Preserve directory order even when a higher ID required a deeper scan.
        for cid in batch:
            if cid in unresolved:
                boundary = (cid, unresolved[cid])
                break
            if cid not in matches:
                continue
            msg, account = matches[cid]
            by_contact[cid] = {
                "id": cid,
                "display_name": _peer_label(msg),
                "channel": msg.channel,
                "account_label": account.label,
            }
            if cid == resume_id:
                by_contact[cid]["timeline_cursor"] = _start_cursor(tenant, actor, cid, msg.id)
        if boundary is not None or len(by_contact) > limit:
            break
    items = list(by_contact.values())[:limit]
    if len(by_contact) > limit:
        boundary = items[-1]["id"]
    elif boundary is None and len(candidate_ids) > window:
        boundary = selected[-1]
    return {
        "items": items,
        "next_cursor": _directory_cursor(scope, boundary) if boundary is not None else None,
    }


def timeline_start(cursor):
    """Preserve a directory locator when changing channels on an authorized page."""
    if isinstance(cursor, str) and len(cursor) <= 512 and cursor.startswith("w."):
        return "w." + cursor[2:].partition(".")[0]
    return None


async def contact_page(session, contact_id, *, channel=None, limit=50, before_id=None, cursor=None):
    tenant, actor = await _actor(session)
    if type(contact_id) is not int or contact_id <= 0:
        raise ContactUnavailable("Contact unavailable")
    if type(limit) is not int or not 1 <= limit <= 100 or channel is not None and channel not in COMMUNICATION_CHANNELS:
        raise ValueError("invalid_page")
    contact = (
        await session.execute(
            select(Contact.id).where(
                Contact.tenant_id == tenant, Contact.id == contact_id, Contact.merged_into_id.is_(None)
            )
        )
    ).scalar_one_or_none()
    if contact is None:
        raise ContactUnavailable("Contact unavailable")

    # Do not disclose private aggregate existence from a guessed numeric ID.
    shared = await session.scalar(
        select(Contact.id).where(Contact.id == contact_id, Contact.tenant_id == tenant, workspace_contact_predicate())
    )
    base = _candidates(tenant, actor)
    scope = tenant, actor, contact_id, channel
    m = UnifiedMessage
    query = base.where(m.contact_id == contact_id)

    # A deep directory result carries a scoped locator, never an access grant.
    # Recheck its message against current account, binding and peer evidence.
    start = None
    page_cursor = cursor
    if locator := timeline_start(cursor):
        try:
            witness = _directory_anchor(("personal-contact-start-v1", tenant, actor, contact_id), locator[2:])
        except ValueError:
            # Keep a guessed private ID indistinguishable from a missing contact.
            witness = None
        if type(witness) is int:
            ref = (await session.execute(query.where(m.id == witness))).all()
            if not await _linked(session, tenant, ref):
                raise ContactUnavailable("Contact unavailable")
            start = locator
            page_cursor = cursor[len(start) + 1 :] if cursor != start else None
            scope = (*scope, witness)

    if channel is not None:
        query = query.where(m.channel == channel)
    anchor = None
    if type(before_id) is int and 0 < before_id <= 2**31 - 1 and cursor is None:
        ref = (await session.execute(query.where(m.id == before_id))).all()
        if await _linked(session, tenant, ref):
            anchor = ref[0][0].sent_at, before_id
            if shared is None:
                start = _start_cursor(tenant, actor, contact_id, before_id)
                scope = (*scope, before_id)
    if shared is None and start is None:
        matches, _ = await _personal_witnesses(session, tenant, base, (contact_id,))
        if not matches:
            raise ContactUnavailable("Contact unavailable")
    if before_id is not None and anchor is None:
        raise ValueError("invalid_cursor")
    if page_cursor is not None:
        anchor = unpack_cursor(scope, page_cursor)
    if anchor:
        query = query.where(tuple_(m.sent_at, m.id) < anchor)

    # Read a bounded window, including room for unresolved peers and one look-ahead.
    # Even an entirely filtered window has a safe continuation, never an unbounded scan.
    window = max(32, 2 * limit)
    rows = (await session.execute(query.order_by(m.sent_at.desc(), m.id.desc()).limit(window + 1))).all()
    linked = await _linked(session, tenant, rows[:window])
    visible = linked[:limit]
    boundary = None
    if len(linked) > limit:
        boundary = visible[-1][0]
    elif len(rows) > window:
        boundary = rows[window - 1][0]
    next_cursor = None
    if boundary is not None:
        next_cursor = pack_cursor(scope, (boundary.sent_at, boundary.id))
        if start:
            next_cursor = f"{start}.{next_cursor}"
    return {
        "contact_id": contact_id,
        "items": [_project(msg, account) for msg, _, account in reversed(visible)],
        "next_before_id": visible[-1][0].id if visible and boundary is not None else None,
        "next_cursor": next_cursor,
        # No global counts: they would disclose invisible connections and coverage outside the page.
        "coverage": "partial",
    }


async def timeline_origin(session, message_id, thread_id):
    """Revalidate the selected reference at form load and again in the task creation transaction."""
    tenant, actor = await _actor(session)
    query = _candidates(tenant, actor).where(
        UnifiedMessage.id == message_id,
        UnifiedMessage.thread_id == thread_id,
        UnifiedMessage.unavailable_at.is_(None),
    )
    visible = await _linked(session, tenant, (await session.execute(query)).all())
    if not visible:
        raise ContactUnavailable("Message unavailable")
    msg, _, account = visible[0]
    return {
        "kind": "timeline",
        "id": msg.id,
        "href": _project(msg, account)["thread_href"],
        "connection_id": account.id,
    }
