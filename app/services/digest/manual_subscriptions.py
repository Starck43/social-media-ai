"""One explicitly requested, already-due digest delivery on disposable custody only."""

from hashlib import sha256
from hmac import compare_digest, new
from json import dumps

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.models import DigestSubscription, DigestSubscriptionBatch, Job, User
from app.models.managers.job_manager import JobManager
from app.models.notifications.digest_subscription import DigestManualIntent, DigestSubscriptionOccurrence
from app.services.digest import native_custody as custody
from app.services.digest import native_subscriptions as native
from app.services.digest import subscriptions
from app.services.planner.canonical_tasks import task_service
from app.types import ActionType


def _require(condition, code="digest_manual_requires_review"):
    if not condition:
        raise PermissionError(code)


def _available():
    return settings.DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED and settings.DB_SCHEMA == "t12_drill"


def manual_job(claim):
    actor_id = claim.initiated_by_user_id
    return _available() and claim.agent_task_id is None and type(actor_id) is int and actor_id > 0


def _scoped_intents(tenant_id, subscription_id):
    return select(DigestManualIntent).filter_by(tenant_id=tenant_id, subscription_id=subscription_id)


async def intent_for_slot(db, sub):
    # Never consult the new evidence table outside the disposable lane. In the
    # lane, even the ordinary direct caller must not bypass an existing intent.
    if not _available():
        return None
    intent = await db.scalar(_scoped_intents(sub.tenant_id, sub.id))
    if intent is None:
        return None
    _require(intent.epoch == sub.native_epoch)
    if sub.native_last_job_id is None:
        _require(intent.due_at == sub.native_due_at)
        return intent
    _require(intent.due_at < sub.native_due_at)
    return None


def _authorization(intent, proof):
    signed = dumps(
        [
            "digest-due-manual-fixture-v1",
            intent.job_id,
            intent.actor_id,
            intent.payer_user_id,
            intent.payer_consent_id,
            intent.payer_consent_version,
            intent.payer_account_id,
            intent.epoch,
            custody._utc(intent.due_at).isoformat(),
            *proof,
        ],
        separators=(",", ":"),
    )
    return new(settings.SECRET_KEY.encode(), signed.encode(), sha256).hexdigest()


def _first_due(sub, proof, due):
    _require(
        sub.native_epoch is not None
        and sub.native_last_job_id is None
        and sub.native_due_at == due
        and compare_digest(sub.native_epoch, custody._epoch(settings.SECRET_KEY, due, proof)),
        "digest_manual_exact_due_required",
    )


def _verify_authority(sub, intent, proof, identity):
    _require(
        intent.actor_id == intent.payer_user_id == identity[1]
        and (intent.payer_consent_id, intent.payer_consent_version, intent.payer_account_id) == proof[-3:]
        and compare_digest(intent.authorization, _authorization(intent, proof)),
        "digest_manual_authority_changed",
    )
    return native._receipt_occurrence(sub, intent)


def _verified(sub, intent, proof, identity):
    _first_due(sub, proof, intent.due_at)
    return _verify_authority(sub, intent, proof, identity)


async def _only_bound_history(db, sub, batch_id):
    batches = await db.scalars(
        select(DigestSubscriptionBatch.id).filter_by(tenant_id=sub.tenant_id, subscription_id=sub.id).limit(2)
    )
    _require(batches.all() == ([] if batch_id is None else [batch_id]))
    _require(
        await db.scalar(
            select(DigestSubscriptionOccurrence.job_id)
            .filter_by(tenant_id=sub.tenant_id, subscription_id=sub.id)
            .limit(1)
        )
        is None
    )


async def _drained(db, sub):
    try:
        await custody._drained(db, sub)
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "55P03":
            raise PermissionError("digest_manual_requires_drain") from None
        raise


async def admit_manual_due_subscription(subscription_id, *, expected_due, now):
    """No automatic trigger or public route calls this fixture-only application service."""
    _require(_available(), "digest_manual_isolated_only")
    _require(type(subscription_id) is int and subscription_id > 0)
    tenant_id = subscriptions._tenant()
    due = custody._utc(expected_due)
    _require(due <= custody._utc(now), "digest_manual_exact_due_required")
    async with async_session_maker() as db, db.begin():
        await custody._isolated(db)
        sub, _, proof, _, identity, _ = await custody._guarded_pair(db, tenant_id, subscription_id)
        _first_due(sub, proof, due)
        await native._authority(db, sub)
        intent = await intent_for_slot(db, sub)
        if intent is not None:
            occurrence = _verified(sub, intent, proof, identity)
            await _only_bound_history(db, sub, intent.batch_id)
            job = await db.scalar(
                select(Job).filter_by(
                    id=intent.job_id,
                    tenant_id=tenant_id,
                    initiated_by_user_id=intent.actor_id,
                    agent_task_id=None,
                    task_run_id=None,
                    job_type=subscriptions.JOB_TYPE,
                )
            )
            _require(job is not None and job.status in {"pending", "running", "done"})
            if job.status == "done":
                await native._settled_receipt(db, sub, intent, occurrence, initiator_id=intent.actor_id)
            return intent.job_id

        await _drained(db, sub)
        await _only_bound_history(db, sub, None)
        job = await JobManager().enqueue(
            subscriptions.JOB_TYPE, session=db, run_at=now, initiated_by_user_id=identity[1], max_attempts=1
        )
        consent_id, consent_version, account_id = proof[-3:]
        intent = DigestManualIntent(
            job_id=job.id,
            tenant_id=tenant_id,
            subscription_id=sub.id,
            task_id=sub.task_id,
            creator_id=sub.creator_id,
            schedule_id=sub.schedule_id,
            actor_id=identity[1],
            payer_user_id=identity[1],
            payer_consent_id=consent_id,
            payer_consent_version=consent_version,
            payer_account_id=account_id,
            epoch=sub.native_epoch,
            period=sub.period,
            timezone_name=sub.native_timezone,
            due_at=due,
        )
        intent.authorization = _authorization(intent, proof)
        db.add(intent)
        await db.flush()
        return job.id


async def claimed_binding(db, job):
    if not manual_job(job) or job.task_run_id is not None:
        return None
    await custody._isolated(db)
    intent = await db.scalar(
        select(DigestManualIntent).filter_by(tenant_id=job.tenant_id, job_id=job.id, actor_id=job.initiated_by_user_id)
    )
    if intent is None:
        return None
    user = await db.scalar(select(User).filter_by(id=intent.actor_id, is_active=True))
    _require(user is not None, "digest_manual_authority_changed")
    # Worker scope comes from verified job/evidence, never from the payload
    # or an ambient web actor. Re-read current membership before every check.
    with permission_scope(user):
        member = await task_service._actor(db, ActionType.UPDATE, member_channel="web")
    with permission_scope(user, member_grants=workspace_grants(member[2])):
        sub, _, proof, _, identity, _ = await custody._guarded_pair(db, job.tenant_id, intent.subscription_id)
        occurrence = _verified(sub, intent, proof, identity)
        await _only_bound_history(db, sub, intent.batch_id)
        alias_version = await native._authority(db, sub)
        version = await db.scalar(
            select(subscriptions._SUBSCRIPTION_VERSION).where(
                DigestSubscription.tenant_id == sub.tenant_id, DigestSubscription.id == sub.id
            )
        )
        _require(version is not None)
        return sub, (version, alias_version), intent, occurrence


async def settled_for_tick(db, sub, intent):
    """Consult the original manual effect before scheduling a distinct recurring receipt."""
    _, _, proof, _, identity, binding = await custody._guarded_pair(db, sub.tenant_id, sub.id)
    occurrence = _verified(sub, intent, proof, identity)
    await _only_bound_history(db, sub, intent.batch_id)
    batch = await native._settled_receipt(db, sub, intent, occurrence, initiator_id=intent.actor_id)
    await _drained(db, sub)
    await custody._verify_settled_recipient(db, sub, batch, binding)
    await custody._still_visible(db, sub, batch, identity)
    return batch.id


async def retained_intent(db, sub, *, lock=False):
    query = _scoped_intents(sub.tenant_id, sub.id)
    return await db.scalar(query.with_for_update(nowait=True) if lock else query)


async def settled_adoption(db, sub, manual, scheduled, occurrence):
    """The authenticated staged tick links an existing manual batch at admission.

    Ordinary native admission cannot adopt an existing unbound period. Require
    the retained, distinct native and manual Jobs and their exact outcomes.
    """
    _require(
        manual.job_id != scheduled.job_id
        and manual.batch_id is not None
        and manual.batch_id == scheduled.batch_id
        and (
            manual.tenant_id,
            manual.subscription_id,
            manual.task_id,
            manual.schedule_id,
            manual.creator_id,
            manual.epoch,
            manual.period,
            manual.timezone_name,
            manual.due_at,
        )
        == (
            scheduled.tenant_id,
            scheduled.subscription_id,
            scheduled.task_id,
            scheduled.schedule_id,
            scheduled.creator_id,
            scheduled.epoch,
            scheduled.period,
            scheduled.timezone_name,
            occurrence.due_at,
        )
        and scheduled.due_at == occurrence.due_at
    )
    # In custody the queue fence has already drained competitors. When this is
    # rechecked on the first old writer, avoid waiting for a busy parent batch.
    exact_batch = await db.scalar(
        select(DigestSubscriptionBatch.id)
        .filter_by(
            id=manual.batch_id,
            tenant_id=sub.tenant_id,
            subscription_id=sub.id,
        )
        .with_for_update(skip_locked=True)
    )
    _require(exact_batch == manual.batch_id)
    manual_batch = await native._settled_receipt(db, sub, manual, occurrence, initiator_id=manual.actor_id)
    scheduled_batch = await native._settled_receipt(db, sub, scheduled, occurrence)
    _require(manual_batch.id == scheduled_batch.id == exact_batch and manual_batch.status == "sent")
    return manual_batch


async def verify_adopted_for_reversal(db, sub, manual, scheduled, proof, identity, binding):
    occurrence = _verify_authority(sub, manual, proof, identity)
    _require(occurrence == native._occurrence(sub, scheduled))
    batch = await settled_adoption(db, sub, manual, scheduled, occurrence)
    await custody._verify_settled_recipient(db, sub, batch, binding)
    await custody._still_visible(db, sub, batch, identity)
    return occurrence.due_at
