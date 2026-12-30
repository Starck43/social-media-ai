"""Explicit sharing of one locally admitted direct IMAP counterpart.

The shared relation is not a ContactIdentity or consent. It never moves the
private identity, message, thread or provider credential. Readers must verify
the grant and live evidence; no caller-supplied peer value or provider I/O.
"""

import hashlib
import hmac
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses
from uuid import uuid4

from sqlalchemy import or_, select

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.pii import PIIError
from app.integrations.task_resource_pins import WorkspaceAccountPin
from app.models import Contact, ContactIdentity, SharedContactProfile, TenantUser, User, WorkspaceRole
from app.models.communications.message import MessageThread, UnifiedMessage
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.services.communications.contact_timeline import _candidates, counterpart
from app.services.communications.history_intake import HistoryUnavailable, history_binding
from app.services.contacts.identity import normalized_identity
from app.services.task_source_eligibility import eligible_connection
from app.services.workspace.task_surface import actor_identity
from app.types import ActionType

MAX_ACTIVE_PER_CONTACT = 30
GRANT_PAGE = 50
GRANT_TTL = timedelta(days=1)


class ShareUnavailable(LookupError):
    """Neutral denial without exposing a source or other decision."""


@dataclass(frozen=True, repr=False)
class ShareEvidence:
    connection_id: int
    message_id: int
    source_contact_id: int
    peer_key: str
    email: str
    account_pin: str
    history_pin: str
    snapshot: str


def _proof(*parts):
    return hmac.new(
        settings.SECRET_KEY.encode(),
        b"shared-profile-v1\0" + json.dumps(parts, default=str, separators=(",", ":")).encode(),
        hashlib.sha256,
    ).hexdigest()


def direct_mail_evidence(msg, thread, account, target):
    """Fail closed for legacy/no journal, groups, unavailable and changed UID epochs."""
    try:
        if (
            msg.channel != "email"
            or msg.direction != "inbound"
            or msg.is_hidden
            or msg.unavailable_at is not None
            or not msg.content_hash
            or account.auth_method != "app_password"
            or account.state != "verified"
            or not account.is_active
            or type(msg.contact_id) is not int
            or msg.contact_id <= 0
        ):
            raise ShareUnavailable()
        binding = history_binding(account)
        marker = account.config.get("history_cursor")
        if not binding or not isinstance(marker, dict) or marker.get("binding") != binding.digest:
            raise ShareUnavailable()
        folder, validity, uid = msg.original_id.rsplit(":", 2)
        state = account.config.get("imap_sync_state", {}).get(folder, {})
        if (
            folder not in binding.folders
            or not validity.isdecimal()
            or not uid.isdecimal()
            or int(validity) != state.get("uidvalidity")
            or not 0 < int(uid) <= state.get("last_uid", 0)
            or state.get("uidvalidity_reset_pending")
        ):
            raise ShareUnavailable()
        addresses = getaddresses([msg.sender_encrypted or ""])
        recipients = getaddresses([msg.recipient_encrypted or ""])
        if len(addresses) != 1 or len(recipients) != 1:
            raise ShareUnavailable()
        email = normalized_identity("email", addresses[0][1])
        owner = normalized_identity("email", account.account_key)
        if email == owner or normalized_identity("email", recipients[0][1]) != owner:
            raise ShareUnavailable()
        peer = counterpart(msg, thread, account)
        if not peer or peer[:2] != (account.id, "email"):
            raise ShareUnavailable()
        return ShareEvidence(
            account.id,
            msg.id,
            msg.contact_id,
            peer[2],
            email,
            WorkspaceAccountPin.from_connection(account).digest,
            binding.digest,
            _proof(
                account.id,
                msg.id,
                msg.contact_id,
                msg.content_hash,
                msg.updated_at,
                thread.id,
                peer[2],
                target.id,
                target.pii_updated_at,
                target.updated_at,
                binding.digest,
            ),
        )
    except (HistoryUnavailable, PIIError, ValueError, TypeError, AttributeError):
        raise ShareUnavailable("profile_unavailable") from None


async def _authority(session, *, write=False, allow_disabled=False):
    if not allow_disabled and not settings.CONTACT_PROFILE_SHARING_ENABLED:
        raise PermissionError("profile_share_disabled")
    tenant, actor, role = await actor_identity(session, "contact", ActionType.VIEW, write_lock=write)
    if not {("contact", ActionType.UPDATE), ("unifiedmessage", ActionType.VIEW)}.issubset(workspace_grants(role)):
        raise PermissionError("profile_share_denied")
    return tenant, actor


async def _target(session, tenant, target_id, *, lock=True):
    from app.services.contacts.audience import workspace_contact_predicate

    stmt = select(Contact).where(
        Contact.tenant_id == tenant,
        Contact.id == target_id,
        Contact.merged_into_id.is_(None),
        workspace_contact_predicate(),
    )
    if lock:
        stmt = stmt.with_for_update()
    target = await session.scalar(stmt.execution_options(populate_existing=True))
    if target is None:
        raise ShareUnavailable("profile_unavailable")
    return target


async def _evidence(session, tenant, actor, message_id, target, *, lock=True):
    stmt = _candidates(tenant, actor).where(UnifiedMessage.id == message_id)
    if lock:
        # IMAP locks the connector before writing messages or threads. Lock only
        # the exact owner-scoped connector first, and refuse contention because a
        # concurrent sync may still need workspace FK locks for its writes.
        source_connection = (
            select(UnifiedMessage.connection_id)
            .where(UnifiedMessage.tenant_id == tenant, UnifiedMessage.id == message_id)
            .scalar_subquery()
        )
        connection_id = await session.scalar(
            select(WorkspaceConnection.id)
            .where(*eligible_connection(tenant, actor), WorkspaceConnection.id == source_connection)
            .with_for_update(skip_locked=True)
        )
        if connection_id is None:
            raise ShareUnavailable("profile_unavailable")
        # Re-read the evidence under the exact connector lock. A concurrent
        # source erasure or prune can take the other parent locks in another order.
        stmt = stmt.where(WorkspaceConnection.id == connection_id).with_for_update(
            of=(UnifiedMessage, MessageThread, Contact), skip_locked=True
        )
    row = (await session.execute(stmt)).one_or_none()
    if row is None:
        raise ShareUnavailable("profile_unavailable")
    msg, thread, account = row
    evidence = direct_mail_evidence(msg, thread, account, target)
    identity_query = select(ContactIdentity.id).where(
        ContactIdentity.tenant_id == tenant,
        ContactIdentity.contact_id == msg.contact_id,
        ContactIdentity.connection_id == account.id,
        ContactIdentity.kind == "email",
        ContactIdentity.blind_index == evidence.peer_key,
    )
    if lock:
        identity_query = identity_query.with_for_update(skip_locked=True)
    if await session.scalar(identity_query) is None:
        raise ShareUnavailable("profile_unavailable")
    # A role revocation/regrant or credential replacement must not revive an old share.
    membership = select(TenantUser.id, TenantUser.role_id, TenantUser.updated_at).where(
        TenantUser.tenant_id == tenant, TenantUser.user_id == actor, TenantUser.is_active.is_(True)
    )
    secret = select(WorkspaceConnectionSecret.updated_at).where(WorkspaceConnectionSecret.connection_id == account.id)
    if lock:
        membership = membership.with_for_update(read=True, skip_locked=True)
        secret = secret.with_for_update(read=True, skip_locked=True)
    member_generation = (await session.execute(membership)).one_or_none()
    secret_generation = await session.scalar(secret)
    if member_generation is None or secret_generation is None:
        raise ShareUnavailable("profile_unavailable")
    return replace(evidence, snapshot=_proof(evidence.snapshot, tuple(member_generation), secret_generation))


async def preview_shared_profile(session, *, message_id, contact_id):
    tenant, actor = await _authority(session)
    target = await _target(session, tenant, contact_id, lock=False)
    evidence = await _evidence(session, tenant, actor, message_id, target, lock=False)
    return {
        "message_id": message_id,
        "contact_id": contact_id,
        "contact_name": target.display_name_encrypted,
        "email": evidence.email,
        "snapshot": evidence.snapshot,
        "workspace_id": tenant,
    }


def _same_evidence(row, evidence):
    return (
        evidence.peer_key,
        evidence.connection_id,
        evidence.message_id,
        evidence.source_contact_id,
        evidence.account_pin,
        evidence.history_pin,
        evidence.snapshot,
    ) == (
        row.peer_key,
        row.connection_id,
        row.message_id,
        row.source_contact_id,
        row.account_pin,
        row.history_pin,
        row.evidence_snapshot,
    )


def _live_grant(row):
    return row.state == "applied" or (row.state == "pending" and row.expires_at > datetime.now(timezone.utc))


async def _retire_unavailable_slots(session, tenant, target_id, evidence):
    # Workspace writes are serialized. Verify relevant slots before taking any
    # child locks and skip rows a concurrent parent cascade has locked.
    stmt = (
        select(SharedContactProfile)
        .where(
            SharedContactProfile.tenant_id == tenant,
            SharedContactProfile.state.in_(("pending", "applied")),
            or_(
                SharedContactProfile.contact_id == target_id,
                (SharedContactProfile.connection_id == evidence.connection_id)
                & (SharedContactProfile.peer_key == evidence.peer_key),
            ),
        )
        .order_by(SharedContactProfile.id)
    )
    rows = (await session.scalars(stmt.limit(MAX_ACTIVE_PER_CONTACT + 1))).all()
    states = {}
    for row in rows:
        if not _live_grant(row):
            states[row.id] = "expired"
        elif await _current_grant_evidence(session, row) is None:
            states[row.id] = "stale" if _live_grant(row) else "expired"
    if states:
        locked = (
            await session.scalars(stmt.where(SharedContactProfile.id.in_(states)).with_for_update(skip_locked=True))
        ).all()
        for row in locked:
            row.state = states[row.id]
        await session.flush()


async def grant_shared_profile(session, *, workspace_id, message_id, contact_id, preview_snapshot):
    tenant, actor = await _authority(session, write=True)
    if workspace_id != tenant:
        raise PermissionError("profile_share_denied")
    target = await _target(session, tenant, contact_id)
    e = await _evidence(session, tenant, actor, message_id, target)
    if not isinstance(preview_snapshot, str) or not hmac.compare_digest(preview_snapshot, e.snapshot):
        raise ShareUnavailable("profile_unavailable")
    await _retire_unavailable_slots(session, tenant, contact_id, e)
    active = await session.scalar(
        select(SharedContactProfile).where(
            SharedContactProfile.tenant_id == tenant,
            SharedContactProfile.connection_id == e.connection_id,
            SharedContactProfile.peer_key == e.peer_key,
            SharedContactProfile.state.in_(("pending", "applied")),
        )
    )
    if active is not None:
        if (
            active.grantor_id == actor
            and active.contact_id == contact_id
            and _same_evidence(active, e)
            and _live_grant(active)
        ):
            return active.ref
        raise ShareUnavailable("profile_unavailable")
    other_target_profiles = (
        await session.scalars(
            select(SharedContactProfile.id)
            .where(
                SharedContactProfile.tenant_id == tenant,
                SharedContactProfile.contact_id == contact_id,
                SharedContactProfile.state.in_(("pending", "applied")),
            )
            .limit(MAX_ACTIVE_PER_CONTACT)
        )
    ).all()
    if len(other_target_profiles) >= MAX_ACTIVE_PER_CONTACT:
        raise ShareUnavailable("profile_unavailable")
    row = SharedContactProfile(
        ref=str(uuid4()),
        tenant_id=tenant,
        grantor_id=actor,
        connection_id=e.connection_id,
        message_id=message_id,
        contact_id=contact_id,
        source_contact_id=e.source_contact_id,
        peer_key=e.peer_key,
        account_pin=e.account_pin,
        history_pin=e.history_pin,
        evidence_snapshot=e.snapshot,
        state="pending",
        expires_at=datetime.now(timezone.utc) + GRANT_TTL,
    )
    session.add(row)
    await session.flush()
    return row.ref


async def _grant(session, tenant, actor, grant_id, *, lock=False):
    stmt = select(SharedContactProfile).where(
        SharedContactProfile.tenant_id == tenant,
        SharedContactProfile.ref == grant_id,
        SharedContactProfile.grantor_id == actor,
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = await session.scalar(stmt)
    if row is None:
        raise ShareUnavailable("profile_unavailable")
    return row


async def _apply(session, row, *, key):
    if not _live_grant(row):
        raise ShareUnavailable("profile_unavailable")
    target = await _target(session, row.tenant_id, row.contact_id)
    e = await _evidence(session, row.tenant_id, row.grantor_id, row.message_id, target)
    # Cascade deletion locks the same parents before the child row.
    row = await _grant(session, row.tenant_id, row.grantor_id, row.ref, lock=True)
    if not _same_evidence(row, e):
        raise ShareUnavailable("profile_unavailable")
    if row.state == "applied":
        return "already_applied"
    if not _live_grant(row):
        raise ShareUnavailable("profile_unavailable")
    row.state = "applied"
    row.applied_key = key
    await session.flush()
    return "applied"


async def apply_shared_contact_profile(
    session,
    *,
    grant_id,
    expected_workspace_id,
    expected_connection_id,
    expected_message_id,
    expected_account_pin,
    expected_history_pin,
    expected_principal_id,
    task_id,
    run_id,
    revision,
    step_name,
    idempotency_key,
):
    """T184 writer. Caller separately verifies exact canonical run and admitted evidence."""
    tenant, actor = await _authority(session, write=True)
    if (tenant, actor) != (expected_workspace_id, expected_principal_id):
        raise PermissionError("profile_share_denied")
    if not all(type(item) is int and item > 0 for item in (task_id, run_id, revision)):
        raise ShareUnavailable("profile_unavailable")
    row = await _grant(session, tenant, actor, grant_id)
    if (row.connection_id, row.message_id, row.account_pin, row.history_pin) != (
        expected_connection_id,
        expected_message_id,
        expected_account_pin,
        expected_history_pin,
    ):
        raise ShareUnavailable("profile_unavailable")
    key = _proof(task_id, run_id, revision, step_name, idempotency_key, grant_id)
    status = await _apply(session, row, key=key)
    return {"status": status, "grant_id": row.ref, "contact_id": row.contact_id}


async def confirm_shared_profile(session, *, workspace_id, grant_id):
    tenant, actor = await _authority(session, write=True)
    if tenant != workspace_id:
        raise PermissionError("profile_share_denied")
    row = await _grant(session, tenant, actor, grant_id)
    return await _apply(session, row, key="manual")


async def revoke_shared_profile(session, *, workspace_id, grant_id):
    tenant, actor = await _authority(session, write=True, allow_disabled=True)
    if tenant != workspace_id:
        raise PermissionError("profile_share_denied")
    row = await _grant(session, tenant, actor, grant_id, lock=True)
    if row.state in ("pending", "applied"):
        row.state = "revoked"
        await session.flush()


async def resolve_shared_contact_profile(session, *, grant_id, expected_workspace_id, expected_principal_id):
    tenant, actor = await _authority(session)
    if (tenant, actor) != (expected_workspace_id, expected_principal_id):
        raise PermissionError("profile_share_denied")
    row = await _grant(session, tenant, actor, grant_id)
    if not _live_grant(row):
        raise ShareUnavailable("profile_unavailable")
    target = await _target(session, tenant, row.contact_id, lock=False)
    e = await _evidence(session, tenant, actor, row.message_id, target, lock=False)
    if not _same_evidence(row, e):
        raise ShareUnavailable("profile_unavailable")
    if not _live_grant(row):
        raise ShareUnavailable("profile_unavailable")
    return {
        "grant_id": row.ref,
        "message_id": row.message_id,
        "connection_id": row.connection_id,
        "account_pin": row.account_pin,
        "history_pin": row.history_pin,
    }


async def _grantor_current(session, tenant, actor):
    role = await session.scalar(
        select(WorkspaceRole.codename)
        .join(TenantUser, TenantUser.role_id == WorkspaceRole.id)
        .join(User, User.id == TenantUser.user_id)
        .where(
            TenantUser.tenant_id == tenant,
            TenantUser.user_id == actor,
            TenantUser.is_active.is_(True),
            User.is_active.is_(True),
        )
    )
    return {("contact", ActionType.VIEW), ("contact", ActionType.UPDATE), ("unifiedmessage", ActionType.VIEW)}.issubset(
        workspace_grants(role)
    )


async def _current_grant_evidence(session, row, *, target=None):
    if not _live_grant(row) or not await _grantor_current(session, row.tenant_id, row.grantor_id):
        return None
    try:
        if target is None:
            target = await _target(session, row.tenant_id, row.contact_id, lock=False)
        evidence = await _evidence(session, row.tenant_id, row.grantor_id, row.message_id, target, lock=False)
    except ShareUnavailable:
        return None
    return evidence if _same_evidence(row, evidence) and _live_grant(row) else None


async def live_profile_contact_ids(session, tenant, contact_ids):
    """Find live attachments without writing or projecting private grant data."""
    if not contact_ids:
        return set()
    rows = (
        await session.scalars(
            select(SharedContactProfile).where(
                SharedContactProfile.tenant_id == tenant,
                SharedContactProfile.state.in_(("pending", "applied")),
                or_(
                    SharedContactProfile.contact_id.in_(contact_ids),
                    SharedContactProfile.source_contact_id.in_(contact_ids),
                ),
            )
        )
    ).all()
    blocked = set()
    for row in rows:
        attached = {row.contact_id, row.source_contact_id}.intersection(contact_ids) - blocked
        if attached and await _current_grant_evidence(session, row) is not None:
            blocked.update(attached)
    return blocked


async def projected_shared_profiles(session, contact_id, *, action=ActionType.VIEW):
    """No pending existence, private source/account/message ID, or consent is projected."""
    if not settings.CONTACT_PROFILE_SHARING_ENABLED:
        return []
    tenant, _, _ = await actor_identity(session, "contact", action)
    target = await _target(session, tenant, contact_id, lock=False)
    rows = (
        await session.scalars(
            select(SharedContactProfile)
            .where(
                SharedContactProfile.tenant_id == tenant,
                SharedContactProfile.contact_id == contact_id,
                SharedContactProfile.state == "applied",
            )
            .order_by(SharedContactProfile.id)
            .limit(MAX_ACTIVE_PER_CONTACT)
        )
    ).all()
    output = []
    for row in rows:
        e = await _current_grant_evidence(session, row, target=target)
        if e is None:
            continue
        output.append({"kind": "email", "value": e.email, "verified": False, "workspace_shared": True})
    return output


async def _grant_page(session, tenant, actor, *, before_id=None, connection_ids=()):
    if before_id is not None and (type(before_id) is not int or not 0 < before_id <= 2147483647):
        raise ShareUnavailable("profile_unavailable")
    if len(connection_ids) > 20 or any(type(cid) is not int or not 0 < cid <= 2147483647 for cid in connection_ids):
        raise ShareUnavailable("profile_unavailable")
    stmt = (
        select(SharedContactProfile)
        .where(
            SharedContactProfile.tenant_id == tenant,
            SharedContactProfile.grantor_id == actor,
            SharedContactProfile.state.in_(("pending", "applied")),
        )
        .order_by(SharedContactProfile.id.desc())
    )
    if before_id is not None:
        stmt = stmt.where(SharedContactProfile.id < before_id)
    if connection_ids:
        stmt = stmt.where(SharedContactProfile.connection_id.in_(connection_ids))
    rows = (await session.scalars(stmt.limit(GRANT_PAGE + 1))).all()
    return rows[:GRANT_PAGE], rows[GRANT_PAGE - 1].id if len(rows) > GRANT_PAGE else None


async def _current_choice(session, tenant, row):
    try:
        target = await _target(session, tenant, row.contact_id, lock=False)
    except ShareUnavailable:
        return None
    if await _current_grant_evidence(session, row, target=target) is None:
        return None
    return {"ref": row.ref, "contact_id": row.contact_id, "label": target.display_name_encrypted, "state": row.state}


async def my_grants(session, *, before_id=None):
    tenant, actor = await _authority(session)
    rows, next_id = await _grant_page(session, tenant, actor, before_id=before_id)
    output = []
    for row in rows:
        current = await _current_choice(session, tenant, row)
        output.append(current or {"ref": row.ref, "state": "stale", "contact_id": row.contact_id})
    return {"items": output, "next_before_id": next_id, "workspace_id": tenant}


async def adoption_grant_choices(session, *, before_id=None, connection_ids=()):
    """Only explicit live actor-owned grants, no provider/account/message IDs."""
    tenant, actor = await _authority(session)
    rows, next_id = await _grant_page(session, tenant, actor, before_id=before_id, connection_ids=connection_ids)
    output = []
    for row in rows:
        item = await _current_choice(session, tenant, row)
        if item is not None:
            output.append(item)
    return {"items": output, "next_before_id": next_id}


async def profile_choices(session, contact_id):
    """Bounded recent owner-private evidence candidates; preview revalidates selection."""
    tenant, actor = await _authority(session)
    target = await _target(session, tenant, contact_id, lock=False)
    stmt = (
        _candidates(tenant, actor)
        .where(
            UnifiedMessage.channel == "email",
            UnifiedMessage.direction == "inbound",
            UnifiedMessage.unavailable_at.is_(None),
        )
        .order_by(UnifiedMessage.id.desc())
        .limit(50)
    )
    rows = (await session.execute(stmt)).all()
    output = []
    seen = set()
    for msg, _, _ in rows:
        try:
            e = await _evidence(session, tenant, actor, msg.id, target, lock=False)
        except ShareUnavailable:
            continue
        if (e.connection_id, e.peer_key) in seen:
            continue
        seen.add((e.connection_id, e.peer_key))
        output.append({"id": msg.id, "email": e.email})
    return output
