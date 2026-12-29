"""Dedicated contact review lane; never use generic command dispatch for a merge."""

import hashlib
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, or_, select

from app.core.access_catalog import workspace_grants
from app.core.config import settings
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


def local_merge_available():
    """F1 owns the durable positive marker; never infer origin from missing relationships."""
    return settings.CONTACT_LOCAL_MERGE_ENABLED and getattr(Contact, "workspace_shared", None) is not None


async def _authority(session, *, write=False):
    if not local_merge_available():
        raise PermissionError("contact_decision_disabled")
    tenant, actor, role = await actor_identity(session, "contact", ActionType.VIEW, write_lock=write)
    if ("contact", ActionType.UPDATE) not in workspace_grants(role):
        raise PermissionError("contact_decision_denied")
    return tenant, actor


async def _local_pair(session, tenant, source, target, *, lock=False):
    if any(type(cid) is not int or cid <= 0 for cid in (source, target)) or source == target:
        raise ContactDecisionUnavailable("contact_decision_unavailable")
    if not local_merge_available():
        raise ContactDecisionUnavailable("contact_decision_unavailable")
    ids = (source, target)
    # getattr above prevents emitting SQL for a column not available in standalone T183.
    stmt = (
        select(Contact)
        .where(Contact.tenant_id == tenant, Contact.id.in_(ids), workspace_contact_predicate())
        .order_by(Contact.id)
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update()
    contacts = {row.id: row for row in (await session.scalars(stmt)).all()}
    if set(contacts) != set(ids) or any(
        row.merged_into_id is not None or getattr(row, "workspace_shared", False) is not True
        for row in contacts.values()
    ):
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
    versions = [
        (cid, contacts[cid].workspace_shared, contacts[cid].pii_updated_at, contacts[cid].updated_at) for cid in ids
    ]
    snapshot = hashlib.sha256(json.dumps([versions, identities], default=str).encode()).hexdigest()
    return snapshot, contacts


def _describe(contact):
    return {
        "id": contact.id,
        "name": contact.display_name_encrypted,
        "created_on": contact.created_at.strftime("%d.%m.%Y") if contact.created_at else "",
    }


def _project(row, contacts):
    return {
        "id": row.id,
        "source": _describe(contacts[row.source_contact_id]),
        "target": _describe(contacts[row.target_contact_id]),
    }


def local_merge_extra_predicates():
    # Directory visibility is broader than this unverified local-only merge lane.
    ineligible_identity = exists(
        select(ContactIdentity.id)
        .where(
            ContactIdentity.tenant_id == Contact.tenant_id,
            ContactIdentity.contact_id == Contact.id,
            or_(ContactIdentity.verified.is_(True), ContactIdentity.kind.not_in(("email", "phone"))),
        )
        .correlate(Contact)
    )
    return [
        ~ineligible_identity,
        *(
            ~exists(
                select(model.contact_id)
                .where(
                    model.tenant_id == Contact.tenant_id,
                    model.contact_id == Contact.id,
                )
                .correlate(Contact)
            )
            for model in (ContactConsent, MessageThread, UnifiedMessage, ContactChannelStat, SharedContactProfile)
        ),
    ]


async def local_merge_choices(session, candidate_ids):
    tenant, _ = await _authority(session)
    ids = [cid for cid in candidate_ids if type(cid) is int and cid > 0][:50]
    if not ids:
        return []
    rows = (
        await session.scalars(
            select(Contact)
            .where(
                Contact.tenant_id == tenant,
                Contact.id.in_(ids),
                workspace_contact_predicate(),
                *local_merge_extra_predicates(),
                Contact.merged_into_id.is_(None),
            )
            .order_by(Contact.id)
        )
    ).all()
    return [_describe(row) for row in rows]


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


async def review_context(candidate_ids=()):
    if not local_merge_available():
        return {}
    from sqlalchemy.exc import SQLAlchemyError

    from app.core.database import async_session_maker

    try:
        async with async_session_maker() as session:
            rows = await list_local_merge_decisions(session)
            choices = await local_merge_choices(session, candidate_ids) if candidate_ids else []
    except (PermissionError, SQLAlchemyError):
        return {}
    from app.core.tenant_context import current_tenant_id

    return {
        "contact_merge_review": rows,
        "contact_merge_workspace": current_tenant_id(),
        "contact_merge_choices": choices,
    }
