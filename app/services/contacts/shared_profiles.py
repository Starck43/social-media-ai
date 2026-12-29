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

from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.integrations.task_resource_pins import WorkspaceAccountPin
from app.models import Contact, ContactIdentity, SharedContactProfile, TenantUser, User, WorkspaceRole
from app.models.communications.message import MessageThread, UnifiedMessage
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.services.communications.contact_timeline import _candidates, counterpart
from app.services.communications.history_intake import HistoryUnavailable, history_binding
from app.services.contacts.identity import normalized_identity
from app.services.workspace.task_surface import actor_identity
from app.types import ActionType

MAX_ACTIVE_PER_CONTACT = 30
GRANT_TTL = timedelta(days=1)


class ShareUnavailable(LookupError):
    """Neutral denial without exposing a source or other decision."""


@dataclass(frozen=True, repr=False)
class ShareEvidence:
    connection_id: int
    message_id: int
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
            peer[2],
            email,
            WorkspaceAccountPin.from_connection(account).digest,
            binding.digest,
            _proof(
                account.id,
                msg.id,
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
    except (HistoryUnavailable, ValueError, TypeError, AttributeError):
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
        stmt = stmt.with_for_update(of=(UnifiedMessage, MessageThread, WorkspaceConnection, Contact))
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
        identity_query = identity_query.with_for_update()
    if await session.scalar(identity_query) is None:
        raise ShareUnavailable("profile_unavailable")
    # A role revocation/regrant or credential replacement must not revive an old share.
    membership = select(TenantUser.id, TenantUser.role_id, TenantUser.updated_at).where(
        TenantUser.tenant_id == tenant, TenantUser.user_id == actor, TenantUser.is_active.is_(True)
    )
    secret = select(WorkspaceConnectionSecret.updated_at).where(WorkspaceConnectionSecret.connection_id == account.id)
    if lock:
        membership = membership.with_for_update(read=True)
        secret = secret.with_for_update(read=True)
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


async def grant_shared_profile(session, *, workspace_id, message_id, contact_id, preview_snapshot):
    tenant, actor = await _authority(session, write=True)
    if workspace_id != tenant:
        raise PermissionError("profile_share_denied")
    target = await _target(session, tenant, contact_id)
    e = await _evidence(session, tenant, actor, message_id, target)
    if not isinstance(preview_snapshot, str) or not hmac.compare_digest(preview_snapshot, e.snapshot):
        raise ShareUnavailable("profile_unavailable")
    active = (
        await session.scalars(
            select(SharedContactProfile)
            .where(
                SharedContactProfile.tenant_id == tenant,
                SharedContactProfile.connection_id == e.connection_id,
                SharedContactProfile.peer_key == e.peer_key,
                SharedContactProfile.state.in_(("pending", "applied")),
            )
            .with_for_update()
        )
    ).all()
    for row in active:
        if row.grantor_id == actor and row.contact_id == contact_id and row.evidence_snapshot == e.snapshot:
            return row.ref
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


async def _grant(session, tenant, actor, grant_id):
    row = await session.scalar(
        select(SharedContactProfile)
        .where(
            SharedContactProfile.tenant_id == tenant,
            SharedContactProfile.ref == grant_id,
            SharedContactProfile.grantor_id == actor,
        )
        .with_for_update()
    )
    if row is None:
        raise ShareUnavailable("profile_unavailable")
    return row


async def _apply(session, row, *, key):
    if row.state == "revoked" or (row.state == "pending" and row.expires_at <= datetime.now(timezone.utc)):
        raise ShareUnavailable("profile_unavailable")
    target = await _target(session, row.tenant_id, row.contact_id)
    e = await _evidence(session, row.tenant_id, row.grantor_id, row.message_id, target)
    if (e.peer_key, e.connection_id, e.account_pin, e.history_pin, e.snapshot) != (
        row.peer_key,
        row.connection_id,
        row.account_pin,
        row.history_pin,
        row.evidence_snapshot,
    ):
        raise ShareUnavailable("profile_unavailable")
    if row.state == "applied":
        return "already_applied"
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
    row = await _grant(session, tenant, actor, grant_id)
    row.state = "revoked"
    await session.flush()


async def resolve_shared_contact_profile(session, *, grant_id, expected_workspace_id, expected_principal_id):
    tenant, actor = await _authority(session)
    if (tenant, actor) != (expected_workspace_id, expected_principal_id):
        raise PermissionError("profile_share_denied")
    row = await _grant(session, tenant, actor, grant_id)
    if row.state == "revoked" or (row.state == "pending" and row.expires_at <= datetime.now(timezone.utc)):
        raise ShareUnavailable("profile_unavailable")
    target = await _target(session, tenant, row.contact_id, lock=False)
    e = await _evidence(session, tenant, actor, row.message_id, target, lock=False)
    if (e.peer_key, e.connection_id, e.account_pin, e.history_pin, e.snapshot) != (
        row.peer_key,
        row.connection_id,
        row.account_pin,
        row.history_pin,
        row.evidence_snapshot,
    ):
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
        if not await _grantor_current(session, tenant, row.grantor_id):
            continue
        try:
            e = await _evidence(session, tenant, row.grantor_id, row.message_id, target, lock=False)
        except ShareUnavailable:
            continue
        if (e.peer_key, e.connection_id, e.account_pin, e.history_pin, e.snapshot) != (
            row.peer_key,
            row.connection_id,
            row.account_pin,
            row.history_pin,
            row.evidence_snapshot,
        ):
            continue
        output.append({"kind": "email", "value": e.email, "verified": False, "workspace_shared": True})
    return output


async def my_grants(session):
    tenant, actor = await _authority(session)
    rows = (
        await session.scalars(
            select(SharedContactProfile)
            .where(
                SharedContactProfile.tenant_id == tenant,
                SharedContactProfile.grantor_id == actor,
                SharedContactProfile.state.in_(("pending", "applied")),
            )
            .order_by(SharedContactProfile.id.desc())
            .limit(50)
        )
    ).all()
    output = []
    for row in rows:
        state = row.state
        try:
            target = await _target(session, tenant, row.contact_id, lock=False)
            e = await _evidence(session, tenant, actor, row.message_id, target, lock=False)
            if e.snapshot != row.evidence_snapshot or (
                state == "pending" and row.expires_at <= datetime.now(timezone.utc)
            ):
                state = "stale"
        except ShareUnavailable:
            state = "stale"
        output.append({"ref": row.ref, "state": state, "contact_id": row.contact_id})
    return output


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
