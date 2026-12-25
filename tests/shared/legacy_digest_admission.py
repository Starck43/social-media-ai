"""Historical digest scheduler and receipt producer for isolated reversal comparisons."""

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.models import DigestSubscription
from app.models.notifications.digest_subscription import DigestSubscriptionOccurrence
from app.services.digest import native_custody as custody
from app.services.digest import protected_handoff
from app.services.digest import restored_subscriptions as restored
from app.services.planner.tasks import PlannerUnavailable


async def for_legacy_alias(db, tenant_id, alias_id):
    return await db.scalar(
        select(DigestSubscription)
        .filter_by(tenant_id=tenant_id, schedule_id=alias_id)
        .execution_options(populate_existing=True)
    )


async def lock_legacy_candidate(db, tenant_id, alias_id):
    """Authenticate before the legacy scheduler's workspace and alias locks."""
    sub = await for_legacy_alias(db, tenant_id, alias_id)
    if sub is None or not protected_handoff.expects_legacy_restore(sub):
        return None
    try:
        async with db.begin_nested():
            async with protected_handoff._recorded_owner(db, tenant_id, sub.id):
                pair = await custody._guarded_pair(db, tenant_id, sub.id)
                current, alias = pair.sub, pair.alias
                record, _ = protected_handoff._check_record(current, pair.proof, "restored")
                protected_handoff._require(alias.id == alias_id and current.native_epoch is None and alias.is_active)
                return current.id, record["generation"], pair.zone
    except PlannerUnavailable:
        raise PermissionError(protected_handoff.HOLD) from None
    except DBAPIError as error:
        if not protected_handoff._lock_busy(error):
            raise
        raise PermissionError(protected_handoff.HOLD) from None


async def for_admission(db, alias, *, scheduled, expected_due, now, fixture=True, protected_guard=None):
    """After the ordinary admission fence, verify the one marked old-writer window."""
    query = select(DigestSubscription).filter_by(tenant_id=alias.tenant_id, schedule_id=alias.id)
    sub = await db.scalar(query)
    if sub is None:
        restored._require(not restored._has_marker(alias.payload))
        return None
    protected = protected_handoff.expects_legacy_restore(sub)
    if not fixture and not protected:
        restored._require(not restored._has_marker(alias.payload))
        return None
    if protected:
        # The scheduler authenticated this exact generation before the workspace
        # and alias locks; never install an actor from inside this lock order.
        record, _ = protected_handoff._record(sub, "restored")
        restored._require(protected_guard is not None and protected_guard[:2] == (sub.id, record["generation"]))
    else:
        if not restored._has_marker(alias.payload) and not await db.scalar(
            restored._rows(sub).with_only_columns(DigestSubscriptionOccurrence.job_id).limit(1)
        ):
            return None
        await custody._isolated(db)
    # The old admission is already holding alias and workspace. Never wait for
    # a subscription row in this order; a settled native worker may own it.
    sub = await db.scalar(query.with_for_update(skip_locked=True).execution_options(populate_existing=True))
    restored._require(sub is not None and sub.is_active and sub.native_epoch is None and scheduled)
    slot = restored._slot(sub, alias, await restored._history(db, sub))
    due = slot.occurrence
    if protected:
        restored._require(protected_guard[2] == due.timezone_name)
    restored._require(expected_due == alias.next_run_at == due.due_at and due.due_at <= now < due.next_due)
    return (sub, slot)


def record_admission(db, restore, job):
    sub, receipt = restore
    slot = receipt.occurrence
    db.add(
        DigestSubscriptionOccurrence(
            tenant_id=sub.tenant_id,
            subscription_id=sub.id,
            task_id=sub.task_id,
            creator_id=sub.creator_id,
            schedule_id=sub.schedule_id,
            job_id=job.id,
            epoch=receipt.receipt_epoch,
            period=slot.period,
            timezone_name=slot.timezone_name,
            due_at=slot.due_at,
        )
    )
