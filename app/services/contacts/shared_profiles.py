"""Explicit sharing of one locally admitted direct IMAP counterpart.

The shared relation is not a ContactIdentity or consent. It never moves the
private identity, message, thread or provider credential. Readers must verify
the grant and live evidence; no caller-supplied peer value or provider I/O.
"""

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses

from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.integrations.task_resource_pins import WorkspaceAccountPin
from app.models import Contact, ContactIdentity, SharedContactProfile, TenantUser, User, WorkspaceRole
from app.models.communications.message import MessageThread, UnifiedMessage
from app.models.integrations.connection import WorkspaceConnection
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
            msg.channel != "email" or msg.direction != "inbound" or msg.is_hidden
            or msg.unavailable_at is not None or not msg.content_hash
            or account.auth_method != "app_password" or account.state != "verified"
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
            folder not in binding.folders or not validity.isdecimal() or not uid.isdecimal()
            or int(validity) != state.get("uidvalidity") or not 0 < int(uid) <= state.get("last_uid", 0)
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
            account.id, msg.id, peer[2], email,
            WorkspaceAccountPin.from_connection(account).digest, binding.digest,
            _proof(account.id, msg.id, msg.content_hash, msg.updated_at, thread.id, peer[2],
                   target.id, target.pii_updated_at, target.updated_at, binding.digest),
        )
    except (HistoryUnavailable, ValueError, TypeError, AttributeError):
        raise ShareUnavailable("profile_unavailable") from None


async def _authority(session, *, write=False):
    tenant, actor, role = await actor_identity(session, "contact", ActionType.VIEW, write_lock=write)
    if not {
        ("contact", ActionType.UPDATE), ("unifiedmessage", ActionType.VIEW)
    }.issubset(workspace_grants(role)):
        raise PermissionError("profile_share_denied")
    return tenant, actor


async def _target(session, tenant, target_id, *, lock=True):
    from app.services.contacts.audience import workspace_contact_predicate

    stmt = select(Contact).where(
        Contact.tenant_id == tenant, Contact.id == target_id,
        Contact.merged_into_id.is_(None), workspace_contact_predicate(),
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
        ContactIdentity.tenant_id == tenant, ContactIdentity.contact_id == msg.contact_id,
        ContactIdentity.connection_id == account.id, ContactIdentity.kind == "email",
        ContactIdentity.blind_index == evidence.peer_key,
    )
    if lock:
        identity_query = identity_query.with_for_update()
    if await session.scalar(identity_query) is None:
        raise ShareUnavailable("profile_unavailable")
    return evidence


async def preview_shared_profile(session, *, message_id, contact_id):
    tenant, actor = await _authority(session)
    target = await _target(session, tenant, contact_id, lock=False)
    evidence = await _evidence(session, tenant, actor, message_id, target, lock=False)
    return {
        "message_id": message_id, "contact_id": contact_id, "contact_name": target.display_name_encrypted,
        "email": evidence.email, "snapshot": evidence.snapshot,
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
        await session.scalars(select(SharedContactProfile).where(
            SharedContactProfile.tenant_id == tenant,
            SharedContactProfile.connection_id == e.connection_id,
            SharedContactProfile.peer_key == e.peer_key,
            SharedContactProfile.state.in_(("pending", "applied")),
        ).with_for_update())
    ).all()
    for row in active:
        if row.grantor_id == actor and row.contact_id == contact_id and row.evidence_snapshot == e.snapshot:
            return row.id
        raise ShareUnavailable("profile_unavailable")
    other_target_profiles = (
        await session.scalars(select(SharedContactProfile.id).where(
            SharedContactProfile.tenant_id == tenant, SharedContactProfile.contact_id == contact_id,
            SharedContactProfile.state.in_(("pending", "applied")),
        ).limit(MAX_ACTIVE_PER_CONTACT))
    ).all()
    if len(other_target_profiles) >= MAX_ACTIVE_PER_CONTACT:
        raise ShareUnavailable("profile_unavailable")
    row = SharedContactProfile(
        tenant_id=tenant, grantor_id=actor, connection_id=e.connection_id, message_id=message_id,
        contact_id=contact_id, peer_key=e.peer_key, account_pin=e.account_pin, history_pin=e.history_pin,
        evidence_snapshot=e.snapshot, state="pending", expires_at=datetime.now(timezone.utc) + GRANT_TTL,
    )
    session.add(row)
    await session.flush()
    return row.id


async def _grant(session, tenant, actor, grant_id):
    row = await session.scalar(select(SharedContactProfile).where(
        SharedContactProfile.tenant_id == tenant, SharedContactProfile.id == grant_id,
        SharedContactProfile.grantor_id == actor,
    ).with_for_update())
    if row is None:
        raise ShareUnavailable("profile_unavailable")
    return row


async def _apply(session, row, *, key):
    if row.state == "revoked" or (row.state == "pending" and row.expires_at <= datetime.now(timezone.utc)):
        raise ShareUnavailable("profile_unavailable")
    target = await _target(session, row.tenant_id, row.contact_id)
    e = await _evidence(session, row.tenant_id, row.grantor_id, row.message_id, target)
    if (e.peer_key, e.connection_id, e.account_pin, e.history_pin, e.snapshot) != (
        row.peer_key, row.connection_id, row.account_pin, row.history_pin, row.evidence_snapshot
    ):
        raise ShareUnavailable("profile_unavailable")
    if row.state == "applied":
        return "already_applied"
    row.state = "applied"
    row.applied_key = key
    await session.flush()
    return "applied"


async def apply_shared_contact_profile(
    session, *, grant_id, expected_workspace_id, expected_connection_id, expected_message_id,
    expected_account_pin, expected_history_pin, expected_principal_id, task_id, run_id, revision,
    step_name, idempotency_key,
):
    """T184 writer. Caller separately verifies exact canonical run and admitted evidence."""
    tenant, actor = await _authority(session, write=True)
    if (tenant, actor) != (expected_workspace_id, expected_principal_id):
        raise PermissionError("profile_share_denied")
    if not all(type(item) is int and item > 0 for item in (task_id, run_id, revision)):
        raise ShareUnavailable("profile_unavailable")
    row = await _grant(session, tenant, actor, grant_id)
    if (row.connection_id, row.message_id, row.account_pin, row.history_pin) != (
        expected_connection_id, expected_message_id, expected_account_pin, expected_history_pin
    ):
        raise ShareUnavailable("profile_unavailable")
    key = _proof(task_id, run_id, revision, step_name, idempotency_key, grant_id)
    status = await _apply(session, row, key=key)
    return {"status": status, "grant_id": row.id, "contact_id": row.contact_id}


async def confirm_shared_profile(session, *, workspace_id, grant_id):
    tenant, actor = await _authority(session, write=True)
    if tenant != workspace_id:
        raise PermissionError("profile_share_denied")
    row = await _grant(session, tenant, actor, grant_id)
    return await _apply(session, row, key="manual")


async def revoke_shared_profile(session, *, workspace_id, grant_id):
    tenant, actor = await _authority(session, write=True)
    if tenant != workspace_id:
        raise PermissionError("profile_share_denied")
    row = await _grant(session, tenant, actor, grant_id)
    row.state = "revoked"
    await session.flush()
