"""Dedicated contact review lane; never use generic command dispatch for a merge."""

import hashlib
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.models import Contact, ContactConsent, ContactIdentity, ContactMergeDecision, SharedContactProfile
from app.models.communications.message import ContactChannelStat, MessageThread, UnifiedMessage
from app.models.crm.entity import CrmEntity
from app.services.contacts.audience import workspace_contact_predicate
from app.services.contacts.reconcile import merge_contacts
from app.services.workspace.task_surface import actor_identity
from app.types import ActionType

MAX_PENDING = 20
DECISION_TTL = timedelta(days=1)


class ContactDecisionUnavailable(LookupError):
    """Neutral denial; never explain which private source exists."""


async def _authority(session, *, write=False):
    tenant, actor, role = await actor_identity(session, "contact", ActionType.VIEW, write_lock=write)
    if ("contact", ActionType.UPDATE) not in workspace_grants(role):
        raise PermissionError("contact_decision_denied")
    return tenant, actor


async def _local_pair(session, tenant, source, target, *, lock=False):
    if any(type(cid) is not int or cid <= 0 for cid in (source, target)) or source == target:
        raise ContactDecisionUnavailable("contact_decision_unavailable")
    ids = (source, target)
    stmt = (
        select(Contact)
        .where(Contact.tenant_id == tenant, Contact.id.in_(ids), workspace_contact_predicate())
        .order_by(Contact.id)
    )
    if lock:
        stmt = stmt.with_for_update()
    contacts = {row.id: row for row in (await session.scalars(stmt)).all()}
    if set(contacts) != set(ids) or any(row.merged_into_id is not None for row in contacts.values()):
        raise ContactDecisionUnavailable("contact_decision_unavailable")

    for model in (ContactConsent, MessageThread, UnifiedMessage, ContactChannelStat, CrmEntity, SharedContactProfile):
        linked = await session.scalar(
            select(model.contact_id).where(model.tenant_id == tenant, model.contact_id.in_(ids)).limit(1)
        )
        if linked is not None:
            raise ContactDecisionUnavailable("contact_decision_unavailable")

    stmt = (
        select(
            ContactIdentity.id,
            ContactIdentity.contact_id,
            ContactIdentity.kind,
            ContactIdentity.connection_id,
            ContactIdentity.verified,
            ContactIdentity.source_native_id_encrypted.is_not(None),
            ContactIdentity.pii_updated_at,
            ContactIdentity.updated_at,
        )
        .where(ContactIdentity.tenant_id == tenant, ContactIdentity.contact_id.in_(ids))
        .order_by(ContactIdentity.id)
        .limit(101)
    )
    if lock:
        stmt = stmt.with_for_update()
    identities = [tuple(row) for row in (await session.execute(stmt)).all()]
    if len(identities) > 100 or any(
        kind not in {"email", "phone"} or connection is not None or verified or provenance
        for _, _, kind, connection, verified, provenance, _, _ in identities
    ):
        raise ContactDecisionUnavailable("contact_decision_unavailable")
    versions = [(cid, contacts[cid].pii_updated_at, contacts[cid].updated_at) for cid in ids]
    snapshot = hashlib.sha256(json.dumps([versions, identities], default=str).encode()).hexdigest()
    return snapshot, contacts


def _project(row, contacts):
    return {
        "id": row.id,
        "source": contacts[row.source_contact_id].display_name_encrypted,
        "target": contacts[row.target_contact_id].display_name_encrypted,
    }


async def propose_local_merge(session, source, target):
    tenant, actor = await _authority(session, write=True)
    now = datetime.now(timezone.utc)
    snapshot, _ = await _local_pair(session, tenant, source, target, lock=True)
    pending = (
        await session.scalars(
            select(ContactMergeDecision)
            .where(
                ContactMergeDecision.tenant_id == tenant,
                ContactMergeDecision.actor_id == actor,
                ContactMergeDecision.state == "pending",
                ContactMergeDecision.expires_at > now,
            )
            .limit(MAX_PENDING)
        )
    ).all()
    for row in pending:
        if (row.source_contact_id, row.target_contact_id, row.snapshot) == (source, target, snapshot):
            return row.id
    if len(pending) >= MAX_PENDING:
        raise ContactDecisionUnavailable("contact_decision_unavailable")
    row = ContactMergeDecision(
        tenant_id=tenant,
        actor_id=actor,
        source_contact_id=source,
        target_contact_id=target,
        snapshot=snapshot,
        state="pending",
        expires_at=now + DECISION_TTL,
    )
    session.add(row)
    await session.flush()
    return row.id


async def list_local_merge_decisions(session):
    tenant, actor = await _authority(session)
    rows = (
        await session.scalars(
            select(ContactMergeDecision)
            .where(
                ContactMergeDecision.tenant_id == tenant,
                ContactMergeDecision.actor_id == actor,
                ContactMergeDecision.state == "pending",
                ContactMergeDecision.expires_at > datetime.now(timezone.utc),
            )
            .order_by(ContactMergeDecision.id.desc())
            .limit(MAX_PENDING)
        )
    ).all()
    result = []
    for row in rows:
        try:
            snapshot, contacts = await _local_pair(session, tenant, row.source_contact_id, row.target_contact_id)
        except ContactDecisionUnavailable:
            continue
        if snapshot == row.snapshot:
            result.append(_project(row, contacts))
    return result


async def decide_local_merge(session, decision_id, *, approve):
    tenant, actor = await _authority(session, write=True)
    row = await session.scalar(
        select(ContactMergeDecision)
        .where(
            ContactMergeDecision.tenant_id == tenant,
            ContactMergeDecision.actor_id == actor,
            ContactMergeDecision.id == decision_id,
        )
        .with_for_update()
    )
    if row is None:
        raise ContactDecisionUnavailable("contact_decision_unavailable")
    if row.state != "pending":
        return row.state
    if row.expires_at <= datetime.now(timezone.utc):
        row.state = "stale"
    elif not approve:
        row.state = "rejected"
    else:
        try:
            snapshot, _ = await _local_pair(session, tenant, row.source_contact_id, row.target_contact_id, lock=True)
        except ContactDecisionUnavailable:
            snapshot = None
        if snapshot != row.snapshot:
            row.state = "stale"
        else:
            # Deliberate survivor selection preserves all of the survivor's editable fields.
            choices = dict.fromkeys(
                ("display_name", "notes", "birthday", "anniversary", "standing", "preferred_channel"), "target"
            )
            await merge_contacts(
                session,
                source_contact_id=row.source_contact_id,
                target_contact_id=row.target_contact_id,
                field_choices=choices,
                actor_id=actor,
            )
            row.state = "approved"
    await session.flush()
    return row.state


async def review_context():
    from sqlalchemy.exc import SQLAlchemyError

    from app.core.database import async_session_maker

    try:
        async with async_session_maker() as session:
            rows = await list_local_merge_decisions(session)
    except (PermissionError, SQLAlchemyError):
        return {}
    from app.core.tenant_context import current_tenant_id

    return {"contact_merge_review": rows, "contact_merge_workspace": current_tenant_id()}
