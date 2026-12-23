"""Opt-in native admission and an explicit, disposable single-subscription tick."""

from datetime import datetime
from hmac import compare_digest

from sqlalchemy import literal_column, select
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import DigestRun, DigestSubscription, DigestSubscriptionBatch, Job, Tenant
from app.models.managers.job_manager import JobManager
from app.models.notifications.digest_subscription import DigestSubscriptionOccurrence
from app.services.digest import subscriptions
from app.services.digest.checkpoints import load_checkpoint, reconstruct_html_parts
from app.services.digest.delivery_outcomes import summarize_delivery
from app.services.digest.html_parts import SPLITTER_VERSION
from app.services.digest.subscription_occurrence import DigestOccurrence
from app.tasks.cron import resolve_tz
from app.tasks.schedule_storage import delivery_paused, require_schedule_storage


def _require(condition, code="subscription_occurrence_unavailable"):
    if not condition:
        raise PermissionError(code)


def native_job(claim):
    return (
        settings.DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED
        and claim.agent_task_id is None
        and claim.initiated_by_user_id is None
    )


def _rows(tenant_id):
    return select(DigestSubscription).where(
        DigestSubscription.tenant_id == tenant_id,
        DigestSubscription.is_active.is_(True),
        DigestSubscription.native_epoch.is_not(None),
    )


def _admissions(tenant_id):
    return select(DigestSubscriptionOccurrence).filter_by(tenant_id=tenant_id)


def receipt_key(receipt):
    if receipt is None:
        return None
    return (
        receipt.tenant_id,
        receipt.job_id,
        receipt.subscription_id,
        receipt.epoch,
        receipt.task_id,
        receipt.creator_id,
        receipt.schedule_id,
        receipt.period,
        receipt.timezone_name,
        receipt.due_at,
        receipt.batch_id,
    )


def _receipt_occurrence(sub, receipt):
    """Validate the durable scope without assuming this is the latest receipt."""
    _require(
        (
            receipt.tenant_id,
            receipt.subscription_id,
            receipt.epoch,
            receipt.task_id,
            receipt.creator_id,
            receipt.schedule_id,
            receipt.period,
            receipt.timezone_name,
        )
        == (
            sub.tenant_id,
            sub.id,
            sub.native_epoch,
            sub.task_id,
            sub.creator_id,
            sub.schedule_id,
            sub.period,
            sub.native_timezone,
        )
    )
    return DigestOccurrence(receipt.period, receipt.timezone_name, receipt.due_at)


def _occurrence(sub, receipt):
    occurrence = _receipt_occurrence(sub, receipt)
    _require(receipt.job_id == sub.native_last_job_id and occurrence.next_due == sub.native_due_at)
    return occurrence


async def _authority(session, sub):
    await require_schedule_storage(session)
    from app.models import AgentTask

    workspace = await session.get(Tenant, sub.tenant_id)
    found = (
        await session.execute(
            select(AgentTask, literal_column("agent_tasks.xmin::text")).filter_by(
                id=sub.schedule_id,
                tenant_id=sub.tenant_id,
                is_active=False,
                job_type=subscriptions.JOB_TYPE,
                next_run_at=None,
            )
        )
    ).one_or_none()
    _require(found is not None)
    alias, version = found
    _require(
        workspace is not None
        and workspace.is_active
        and resolve_tz(workspace) == sub.native_timezone
        and alias.name == f"task-digest:{sub.task_id}"
        and alias.cron_expr == subscriptions.PRESETS[sub.period]
        and alias.payload == {}
        and alias.agent_scenario_id is None
        and alias.trigger_type is None
        and alias.action_type is None
        and alias.trigger_config == {}
        and not alias.dry_run
        and alias.launch_key is None
        and alias.launch_fingerprint is None
        and alias.launch_job_id is None
        and alias.rate_limit_per_hour is None
        and alias.cooldown_seconds is None
    )
    return version


async def claimed_binding(session, job, *, lock=False):
    """An alias-free job ID alone is never permission to resolve another subscription."""
    if not native_job(job) or job.task_run_id is not None:
        return None
    receipt = await session.scalar(_admissions(job.tenant_id).filter_by(job_id=job.id))
    if receipt is None:
        return None
    from app.services.digest import protected_handoff

    protected = await protected_handoff.is_native_job(session, job.tenant_id, job.id)
    if protected:
        await protected_handoff.bind_native_worker(session, job.tenant_id, receipt.subscription_id)
        job = await subscriptions._claim(session, lock=lock, _protected_fenced=True)
    query = (
        _rows(job.tenant_id)
        .where(DigestSubscription.id == receipt.subscription_id)
        .add_columns(subscriptions._SUBSCRIPTION_VERSION)
    )
    selected = (await session.execute(query.with_for_update(of=DigestSubscription) if lock else query)).one_or_none()
    if selected is None:
        return None
    sub, version = selected
    occurrence = _occurrence(sub, receipt)
    # Both xmin values fence an in-flight attempt only; never persist them.
    alias_version = await _authority(session, sub)
    return sub, (version, alias_version), receipt, occurrence


async def bound_batch(session, sub, receipt, occurrence):
    """Reopen only this receipt's window and run. Never manufacture missing proof."""
    if receipt.batch_id is None:
        existing = await session.scalar(
            select(DigestSubscriptionBatch.id).filter_by(
                tenant_id=sub.tenant_id,
                subscription_id=sub.id,
                period_start=occurrence.window[0],
                period_end=occurrence.window[1],
            )
        )
        _require(existing is None, "subscription_occurrence_unbound_history")
        return None
    batch = await session.scalar(
        select(DigestSubscriptionBatch)
        .filter_by(
            tenant_id=sub.tenant_id,
            subscription_id=sub.id,
            id=receipt.batch_id,
        )
        .with_for_update()
    )
    _require(batch is not None and (batch.period_start, batch.period_end) == occurrence.window)
    if batch.status == "skipped":
        _require(batch.analysis_ids == [] and batch.run_id is None and batch.generation is None)
        return batch
    run = await session.scalar(select(DigestRun).filter_by(id=batch.run_id, tenant_id=sub.tenant_id))
    _require(
        run is not None
        and run.agent_task_id is None
        and run.period == sub.period
        and (run.period_start, run.period_end) == occurrence.window
        and run.status == batch.status
        and batch.status in {"sent", "pending"}
        and batch.analysis_ids
    )
    state = load_checkpoint(
        run.delivery_state,
        run_id=run.id,
        tenant_id=sub.tenant_id,
        generation=batch.generation,
        content=run.content,
        splitter=SPLITTER_VERSION,
    )
    reconstruct_html_parts(state, run.content)
    outcome = summarize_delivery(state)
    if batch.status == "sent":
        _require(outcome["status"] == "sent")
    else:
        _require(outcome["uncertain_parts"] == 0, "subscription_occurrence_requires_review")
    return batch


async def _check_predecessor(session, sub, *, protected_authority=None):
    if sub.native_last_job_id is None:
        existing = await session.scalar(
            select(DigestSubscriptionBatch.id).filter_by(tenant_id=sub.tenant_id, subscription_id=sub.id).limit(1)
        )
        _require(existing is None, "subscription_occurrence_unbound_history")
        outstanding = await session.scalar(
            select(Job.id)
            .where(
                Job.tenant_id == sub.tenant_id,
                Job.agent_task_id == sub.schedule_id,
                Job.status != "done",
            )
            .limit(1)
        )
        _require(outstanding is None, "subscription_occurrence_requires_drain")
        return
    previous = await session.scalar(_admissions(sub.tenant_id).filter_by(job_id=sub.native_last_job_id))
    _require(previous is not None)
    occurrence = _occurrence(sub, previous)
    batch = await _settled_receipt(session, sub, previous, occurrence)
    if protected_authority is not None:
        from app.services.digest import native_custody

        identity, target = protected_authority
        await native_custody._verify_settled_recipient(session, sub, batch, target)
        await native_custody._still_visible(session, sub, batch, identity)


async def _settled_receipt(session, sub, receipt, occurrence):
    """Verify the exact terminal native job and its bound batch."""
    batch = await bound_batch(session, sub, receipt, occurrence)
    job = await session.scalar(
        select(Job).filter_by(
            tenant_id=sub.tenant_id,
            id=receipt.job_id,
            status="done",
            job_type=subscriptions.JOB_TYPE,
            agent_task_id=None,
            initiated_by_user_id=None,
            task_run_id=None,
        )
    )
    _require(
        batch is not None
        and batch.status in {"sent", "skipped"}
        and job is not None
        and isinstance(job.result, dict)
        and type(job.result.get("batch_id")) is int
        and job.result["batch_id"] == batch.id
        and job.result.get("status") == batch.status,
        "subscription_occurrence_requires_drain",
    )
    return batch


async def _lock_isolated_tick_actor(session):
    from app.services.digest import native_custody
    from app.services.planner.canonical_tasks import task_service
    from app.types import ActionType

    await native_custody._isolated(session)
    # Planner locks User before Tenant. Acquire that order before the native
    # workspace gate so custody can recheck the same actor without inversion.
    await task_service._actor(session, ActionType.UPDATE, member_channel="web")


async def _check_tick_custody(session, sub):
    # The explicit tick does not confer authority. Recheck the same owner,
    # payer, recipient, alias and signed epoch as the custody operation under
    # the workspace and row locks, before creating any admission.
    from app.services.digest import native_custody

    _, _, proof, _, _, _ = await native_custody._guarded_pair(session, sub.tenant_id, sub.id)
    receipt = await session.scalar(
        _admissions(sub.tenant_id)
        .filter_by(
            subscription_id=sub.id,
            epoch=sub.native_epoch,
            task_id=sub.task_id,
            creator_id=sub.creator_id,
            schedule_id=sub.schedule_id,
            period=sub.period,
            timezone_name=sub.native_timezone,
        )
        .order_by(DigestSubscriptionOccurrence.due_at)
        .limit(1)
    )
    _require((receipt is None) == (sub.native_last_job_id is None), "digest_custody_missing_native_receipt")
    original_due = sub.native_due_at if receipt is None else receipt.due_at
    _require(
        compare_digest(sub.native_epoch, native_custody._epoch(settings.SECRET_KEY, original_due, proof)),
        "digest_custody_authority_changed",
    )


async def admit_due_subscription(
    subscription_id: int, observed_due: datetime, *, now: datetime, _isolated_tick: bool = False
) -> int | None:
    """Application queue producer for a preprepared slot. Never changes a legacy alias."""
    if delivery_paused(subscriptions.JOB_TYPE) or not settings.DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED:
        return None
    _require(type(subscription_id) is int and subscription_id > 0)
    _require(isinstance(now, datetime) and now.utcoffset() is not None)
    tenant_id = subscriptions._tenant()
    async with async_session_maker() as session, session.begin():
        if _isolated_tick:
            await _lock_isolated_tick_actor(session)
        await JobManager.lock_source_admission(session, tenant_id)
        # The native worker may already hold this row while rechecking its
        # workspace. Never wait for it with the isolated tick's workspace lock.
        cursor = _rows(tenant_id).where(DigestSubscription.id == subscription_id).with_for_update(nowait=_isolated_tick)
        try:
            sub = await session.scalar(cursor)
        except DBAPIError as exc:
            if _isolated_tick and getattr(exc.orig, "sqlstate", None) == "55P03":
                # Let session.begin() roll back before tick_isolated_subscription reports HOLD.
                raise PermissionError("digest_custody_subscription_busy") from None
            raise
        if sub is None or sub.native_due_at != observed_due or sub.native_due_at > now:
            return None
        if _isolated_tick:
            await _check_tick_custody(session, sub)
        from app.services.digest import protected_handoff

        _require(not protected_handoff.native_bound(sub))
        await _authority(session, sub)
        return await _admit_locked(session, sub, now)


async def _admit_locked(session, sub, now, *, protected_authority=None):
    tenant_id = sub.tenant_id
    async with subscriptions._principal(session, sub):
        _require(not sub.last_error, "subscription_occurrence_requires_review")
        await _check_predecessor(session, sub, protected_authority=protected_authority)
        occurrence = DigestOccurrence(sub.period, sub.native_timezone, sub.native_due_at)
        job = await JobManager().enqueue(subscriptions.JOB_TYPE, session=session, run_at=now)
        session.add(
            DigestSubscriptionOccurrence(
                tenant_id=tenant_id,
                job_id=job.id,
                subscription_id=sub.id,
                task_id=sub.task_id,
                creator_id=sub.creator_id,
                schedule_id=sub.schedule_id,
                epoch=sub.native_epoch,
                period=sub.period,
                timezone_name=sub.native_timezone,
                due_at=occurrence.due_at,
            )
        )
        sub.native_due_at = occurrence.next_due
        sub.native_last_job_id = job.id
        await session.flush()
        return job.id


async def tick_isolated_subscription(tenant_id: int, subscription_id: int, *, now: datetime) -> dict[str, int]:
    """Observe one explicitly nominated cursor; ordinary scheduler ticks do not call this."""
    stats = {"due": 0, "enqueued": 0, "failed": 0}
    if (
        delivery_paused(subscriptions.JOB_TYPE)
        or not settings.DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED
        or settings.DB_SCHEMA != "t12_drill"
    ):
        return stats
    _require(type(subscription_id) is int and subscription_id > 0 and tenant_id == subscriptions._tenant())
    _require(isinstance(now, datetime) and now.utcoffset() is not None)

    from app.services.digest import native_custody
    from app.services.planner.tasks import PlannerUnavailable

    async with async_session_maker() as session:
        try:
            await native_custody._isolated(session)
        except PermissionError:
            return stats
        observed_due = await session.scalar(
            _rows(tenant_id)
            .with_only_columns(DigestSubscription.native_due_at)
            .where(DigestSubscription.id == subscription_id, DigestSubscription.native_due_at <= now)
        )
    if observed_due is None:
        return stats
    stats["due"] = 1
    try:
        job_id = await admit_due_subscription(subscription_id, observed_due, now=now, _isolated_tick=True)
    except (PermissionError, PlannerUnavailable):
        stats["failed"] = 1
    else:
        stats["enqueued"] = int(job_id is not None)
    return stats
