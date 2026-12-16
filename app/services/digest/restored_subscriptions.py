"""One original-due legacy successor for a confirmed disposable digest reversal."""

from dataclasses import dataclass
from datetime import datetime
from hmac import compare_digest

from sqlalchemy import literal_column, select
from sqlalchemy.exc import DBAPIError

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.permissions import permission_scope
from app.models import ActionAuditEvent, AgentTask, DigestSubscription, User
from app.models.notifications.digest_subscription import DigestSubscriptionOccurrence
from app.services.digest import native_custody as custody
from app.services.digest import subscriptions
from app.services.digest.subscription_occurrence import DigestOccurrence
from app.services.planner.canonical_tasks import task_service
from app.types import ActionType

MARKER = "_t98_restored_digest"
HOLD = "digest_restored_occurrence_requires_review"
_ALIAS_VERSION = literal_column("agent_tasks.xmin::text")


@dataclass(frozen=True)
class RestoredSlot:
    occurrence: DigestOccurrence
    receipt_epoch: str
    authority: str


def _require(condition):
    if not condition:
        raise PermissionError(HOLD)


def _fingerprint(rows):
    return tuple((row.job_id, row.epoch, row.batch_id, custody._utc(row.due_at).isoformat()) for row in rows)


def _scope(sub, zone):
    return (sub.tenant_id, sub.id, sub.task_id, sub.schedule_id, sub.creator_id, sub.period, zone)


def _signature(sub, due, zone, rows, authority):
    return custody._epoch(
        settings.SECRET_KEY, due, ("restored-legacy-digest-v1", *_scope(sub, zone), _fingerprint(rows), authority)
    )


def marker_at_reversal(sub, due, zone, rows, proof):
    authority = custody._epoch(settings.SECRET_KEY, due, ("restored-legacy-authority-v1", *proof))
    return {
        MARKER: {
            "due": custody._utc(due).isoformat(),
            "zone": zone,
            "authority": authority,
            "signature": _signature(sub, due, zone, rows, authority),
        },
    }


def _rows(sub):
    return (
        select(DigestSubscriptionOccurrence)
        .filter_by(tenant_id=sub.tenant_id, subscription_id=sub.id)
        .order_by(DigestSubscriptionOccurrence.due_at, DigestSubscriptionOccurrence.job_id)
    )


async def _history(db, sub, *, restored_job_id=None):
    query = _rows(sub)
    if restored_job_id is not None:
        query = query.where(DigestSubscriptionOccurrence.job_id != restored_job_id)
    return list(await db.scalars(query.limit(3)))


def _has_marker(payload):
    return isinstance(payload, dict) and MARKER in payload


def _slot(sub, alias, rows):
    _require(
        alias.is_active
        and alias.job_type == subscriptions.JOB_TYPE
        and alias.name == f"task-digest:{sub.task_id}"
        and alias.cron_expr == subscriptions.PRESETS[sub.period]
        and not alias.dry_run
        and alias.agent_scenario_id is None
        and alias.trigger_type is None
        and alias.action_type is None
        and alias.trigger_config == {}
        and alias.launch_key is None
        and alias.launch_job_id is None
        and alias.launch_fingerprint is None
        and alias.rate_limit_per_hour is None
        and alias.cooldown_seconds is None
        and isinstance(alias.payload, dict)
        and set(alias.payload) == {MARKER}
        and 1 <= len(rows) <= 2
    )
    data = alias.payload[MARKER]
    _require(
        isinstance(data, dict)
        and set(data) == {"due", "zone", "authority", "signature"}
        and all(isinstance(value, str) and value.isascii() for value in data.values())
    )
    try:
        parsed_due = datetime.fromisoformat(data["due"])
        _require(custody._utc(parsed_due).isoformat() == data["due"])
        slot = DigestOccurrence(sub.period, data["zone"], parsed_due)
        for row in rows:
            _require(
                (
                    row.tenant_id,
                    row.subscription_id,
                    row.task_id,
                    row.schedule_id,
                    row.creator_id,
                    row.period,
                    row.timezone_name,
                )
                == _scope(sub, slot.timezone_name)
                and row.batch_id is not None
            )
        if len(rows) == 2:
            _require(DigestOccurrence(sub.period, slot.timezone_name, rows[0].due_at).next_due == rows[1].due_at)
        _require(DigestOccurrence(sub.period, slot.timezone_name, rows[-1].due_at).next_due == slot.due_at)
    except ValueError:
        raise PermissionError(HOLD) from None
    signature = _signature(sub, slot.due_at, slot.timezone_name, rows, data["authority"])
    _require(compare_digest(signature, data["signature"]))
    return RestoredSlot(slot, signature, data["authority"])


async def for_admission(db, alias, *, scheduled, expected_due, now, fixture=True, protected_guard=None):
    """After the ordinary admission fence, verify the one marked old-writer window."""
    query = select(DigestSubscription).filter_by(tenant_id=alias.tenant_id, schedule_id=alias.id)
    sub = await db.scalar(query)
    if sub is None:
        _require(not _has_marker(alias.payload))
        return None
    from app.services.digest import protected_handoff

    protected = protected_handoff.expects_legacy_restore(sub)
    if not fixture and not protected:
        _require(not _has_marker(alias.payload))
        return None
    if protected:
        # The scheduler authenticated this exact generation before the workspace
        # and alias locks; never install an actor from inside this lock order.
        record, _ = protected_handoff._record(sub, "restored")
        _require(protected_guard is not None and protected_guard[:2] == (sub.id, record["generation"]))
    else:
        if not _has_marker(alias.payload) and not await db.scalar(
            _rows(sub).with_only_columns(DigestSubscriptionOccurrence.job_id).limit(1)
        ):
            return None
        await custody._isolated(db)
    # The old admission is already holding alias and workspace. Never wait for
    # a subscription row in this order; a settled native worker may own it.
    sub = await db.scalar(query.with_for_update(skip_locked=True).execution_options(populate_existing=True))
    _require(sub is not None and sub.is_active and sub.native_epoch is None and scheduled)
    slot = _slot(sub, alias, await _history(db, sub))
    due = slot.occurrence
    if protected:
        _require(protected_guard[2] == due.timezone_name)
    _require(expected_due == alias.next_run_at == due.due_at and due.due_at <= now < due.next_due)
    return (sub, slot)


def record_admission(db, restore, job):
    sub, restored = restore
    slot = restored.occurrence
    db.add(
        DigestSubscriptionOccurrence(
            tenant_id=sub.tenant_id,
            subscription_id=sub.id,
            task_id=sub.task_id,
            creator_id=sub.creator_id,
            schedule_id=sub.schedule_id,
            job_id=job.id,
            epoch=restored.receipt_epoch,
            period=slot.period,
            timezone_name=slot.timezone_name,
            due_at=slot.due_at,
        )
    )


async def candidate(db, job, *, fixture=True):
    """Recognize existing enrollment separately from the mutable alias marker."""
    query = subscriptions._subscription_query(job)
    sub = await db.scalar(query)
    marked_job = _has_marker(job.payload)
    if sub is None:
        _require(not marked_job)
        return None
    payload = await db.scalar(select(AgentTask.payload).filter_by(id=sub.schedule_id, tenant_id=sub.tenant_id))
    from app.services.digest import protected_handoff

    protected = protected_handoff.expects_legacy_restore(sub)
    if not fixture and not protected:
        _require(not marked_job and not _has_marker(payload))
        return None
    enrolled = (
        protected
        or marked_job
        or _has_marker(payload)
        or await db.scalar(_rows(sub).with_only_columns(DigestSubscriptionOccurrence.job_id).limit(1))
    )
    if not enrolled:
        return None
    _require(marked_job and job.payload == payload and job.initiated_by_user_id is None and job.task_run_id is None)
    return sub


async def claimed_binding(db, job, candidate_sub, *, lock):
    from app.services.digest import protected_handoff

    protected = protected_handoff.expects_legacy_restore(candidate_sub)
    if protected:
        protected_handoff._enabled()
    else:
        await custody._isolated(db)
    user = await db.scalar(select(User).filter_by(id=candidate_sub.creator_id, is_active=True))
    _require(user is not None)
    with permission_scope(user):
        if protected:
            try:
                await protected_handoff.prelock_owner(db, candidate_sub.tenant_id)
            except DBAPIError as error:
                if not protected_handoff._lock_busy(error):
                    raise
                raise PermissionError(HOLD) from None
        member = await task_service._actor(db, ActionType.UPDATE, member_channel="web")
    with permission_scope(user, member_grants=workspace_grants(member[2])):
        sub, alias, proof, zone, _, _ = await custody._guarded_pair(
            db, candidate_sub.tenant_id, candidate_sub.id, restored_successor=True
        )
        if protected:
            protected_handoff._check_record(sub, proof, "restored")
        # Recheck the lease after the owner/workspace fence, not before it.
        job = await subscriptions._claim(db, lock=lock)
        _require(sub.native_epoch is None and alias.payload == job.payload and job.agent_task_id == alias.id)
        restored = _slot(sub, alias, await _history(db, sub, restored_job_id=job.id))
        slot = restored.occurrence
        _require(
            alias.next_run_at == slot.next_due
            and slot.due_at <= alias.last_run_at < slot.next_due
            and zone == slot.timezone_name
            and compare_digest(
                restored.authority,
                custody._epoch(settings.SECRET_KEY, slot.due_at, ("restored-legacy-authority-v1", *proof)),
            )
        )
        receipt = await db.scalar(_rows(sub).where(DigestSubscriptionOccurrence.job_id == job.id))
        _require(
            receipt is not None
            and receipt.epoch == restored.receipt_epoch
            and receipt.due_at == slot.due_at
            and (
                receipt.tenant_id,
                receipt.subscription_id,
                receipt.task_id,
                receipt.schedule_id,
                receipt.creator_id,
                receipt.period,
                receipt.timezone_name,
            )
            == _scope(sub, zone)
        )
        audit = list(
            await db.scalars(
                select(ActionAuditEvent.id)
                .filter_by(
                    tenant_id=sub.tenant_id,
                    job_id=job.id,
                    actor_kind="scheduler",
                    actor_id="scheduler",
                    action="scheduling.task_admit",
                    resource_kind="agent_task",
                    resource_id=str(alias.id),
                    outcome="succeeded",
                    occurred_at=job.created_at,
                )
                .limit(2)
            )
        )
        _require(len(audit) == 1)
        version = await db.scalar(
            select(subscriptions._SUBSCRIPTION_VERSION).where(
                DigestSubscription.id == sub.id,
                DigestSubscription.tenant_id == sub.tenant_id,
            )
        )
        alias_version = await db.scalar(
            select(_ALIAS_VERSION).where(
                AgentTask.id == alias.id,
                AgentTask.tenant_id == sub.tenant_id,
            )
        )
        _require(version is not None and alias_version is not None)
        return sub, (version, alias_version), receipt, slot
