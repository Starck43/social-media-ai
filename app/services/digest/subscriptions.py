"""Tenant-scoped task subscriptions on the existing background queue.

Batches retain exact analysis identities and immutable per-part transport receipts.
A failed batch is resumed before newer content, including across schedule periods.
"""

import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, delete, func, literal_column, select, update

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import current_tenant_id, is_bypass
from app.jobs.progress import current_claim
from app.models import (
    AIAnalytics,
    DigestRun,
    DigestSubscription,
    DigestSubscriptionBatch,
    Job,
    User,
)
from app.models.managers.job_manager import JobManager, valid_job_key
from app.models.notifications.morning_brief import MorningBriefWriter
from app.models.planner import TaskRun
from app.models.planner.legacy import LegacyTaskId
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_execution_plans import _permits
from app.services.task_run_results import visible_artifacts
from app.tasks.schedule_storage import ScheduleRetired, delivery_paused, require_retired_storage
from app.types import ActionType

PRESETS = {"day": "0 9 * * *", "week": "0 9 * * 1", "month": "0 9 1 * *"}
JOB_TYPE = "digest.subscription"


def _tenant():
    tenant = current_tenant_id()
    if is_bypass() or not valid_job_key(tenant):
        raise PermissionError("explicit_workspace_required")
    return tenant


async def configure(session, task_id, period, *, timezone_name):
    """Stop an existing subscription without rearming its retired schedule."""
    if period != "no":
        raise PermissionError("scheduled_delivery_paused")
    tenant = _tenant()
    if not valid_job_key(task_id):
        raise PlannerUnavailable("planner_unavailable")
    identity = await task_service.action_actor(session, ActionType.UPDATE)
    task = await task_service._task(session, task_id, identity, lock=True)
    subscription = await session.scalar(
        select(DigestSubscription)
        .where(
            DigestSubscription.tenant_id == tenant,
            DigestSubscription.task_id == task.id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if subscription is not None:
        from app.services.digest import protected_handoff

        protected_handoff.pause(subscription)
        subscription.is_active = False
        await require_retired_storage(session)
    return subscription


async def _restoration_marker(session, sub):
    raise ScheduleRetired("retired_schedule_reference")


async def _versioned_alias(session, sub, *, lock=False):
    raise ScheduleRetired("retired_schedule_reference")


def _matches_preset(sub, alias):
    """Cursor state and payload depend on the phase of the handoff."""
    return (
        alias.job_type == JOB_TYPE
        and alias.name == f"task-digest:{sub.task_id}"
        and alias.cron_expr == PRESETS[sub.period]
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


async def _other_writer(session, alias):
    """A held or unresolved identity cannot authorize reassignment either."""
    mapping = select(LegacyTaskId.id).filter_by(tenant_id=alias.tenant_id, legacy_namespace="agent", legacy_id=alias.id)
    brief = select(MorningBriefWriter.user_id).filter_by(tenant_id=alias.tenant_id, alias_id=alias.id)
    return await session.scalar(select(mapping.exists() | brief.exists()))


@asynccontextmanager
async def _deleting_task_subscriptions(session, task_ids: list[int]):
    """Remove batches before artifact checks, but keep source links visible until those checks finish."""
    # The deletion command has authorized and locked these tasks in the current workspace.
    tenant_id = _tenant()
    subscriptions = list(
        await session.scalars(
            select(DigestSubscription)
            .where(DigestSubscription.tenant_id == tenant_id, DigestSubscription.task_id.in_(task_ids))
            .order_by(DigestSubscription.id)
            .with_for_update(nowait=True)
            .execution_options(populate_existing=True)
        )
    )
    if subscriptions:
        from app.models.notifications.digest_subscription import DigestDeliveryReceipt as Receipt
        from app.services.digest.canonical_delivery import pending_delivery

        await require_retired_storage(session)
        canonical = [sub.id for sub in subscriptions if sub.schedule_id is None]
        # Deletion may precede the next scheduler/status check. Only a locked,
        # pristine queue entry proves cancellation. Preserve all other uncertainty.
        cancellable = []
        for sub in subscriptions:
            handoff = sub.protected_handoff
            if (
                sub.schedule_id is None
                and isinstance(handoff, dict)
                and handoff.get("mode") == "canonical"
                and handoff.get("phase") == "pending"
                and await pending_delivery(session, sub, lock=True)
            ):
                cancellable.append(sub.native_last_job_id)
        batch_jobs = select(DigestSubscriptionBatch.delivery_job_id).where(
            DigestSubscriptionBatch.tenant_id == tenant_id, DigestSubscriptionBatch.subscription_id.in_(canonical)
        )
        receipt_jobs = select(Receipt.job_id).where(
            Receipt.tenant_id == tenant_id, Receipt.subscription_id.in_(canonical)
        )
        # These jobs are not TaskRun children. Remove their actor and runtime metadata
        # with the authorized subscription, including cancelled manual admissions.
        await session.execute(
            delete(Job).where(
                Job.tenant_id == tenant_id,
                Job.job_type == "digest.canonical",
                Job.task_run_id.is_(None),
                Job.agent_task_id.is_(None),
                Job.id.in_(batch_jobs.union(receipt_jobs)),
            )
        )
        runs = list(
            await session.scalars(
                select(DigestSubscriptionBatch.run_id).where(
                    DigestSubscriptionBatch.tenant_id == tenant_id,
                    DigestSubscriptionBatch.subscription_id.in_(canonical),
                    DigestSubscriptionBatch.run_id.is_not(None),
                )
            )
        )
        await session.execute(
            update(Receipt)
            .where(Receipt.tenant_id == tenant_id, Receipt.subscription_id.in_(canonical))
            .values(
                expires_at=func.coalesce(Receipt.expires_at, datetime.now(timezone.utc) + timedelta(days=30)),
                state=case(
                    (Receipt.state != "pending", Receipt.state),
                    (Receipt.job_id.in_(cancellable), "cancelled"),
                    else_="hold",
                ),
            )
        )
        await session.execute(
            delete(DigestSubscription).where(
                DigestSubscription.tenant_id == tenant_id, DigestSubscription.task_id.in_(task_ids)
            )
        )

        if runs:
            await session.execute(
                delete(DigestRun).where(
                    DigestRun.tenant_id == tenant_id, DigestRun.id.in_(runs), DigestRun.agent_task_id.is_(None)
                )
            )

    yield


async def for_task(session, task_id):
    identity = await task_service.action_actor(session, ActionType.VIEW)
    await task_service._task(session, task_id, identity)
    if not _permits(identity, "digestrun", ActionType.VIEW):
        return None
    return await session.scalar(
        select(DigestSubscription).where(
            DigestSubscription.tenant_id == _tenant(),
            DigestSubscription.task_id == task_id,
        )
    )


@asynccontextmanager
async def _principal(session, subscription):
    user = await session.scalar(select(User).where(User.id == subscription.creator_id, User.is_active.is_(True)))
    if user is None:
        raise PermissionError("subscription_principal_unavailable")
    with permission_scope(user):
        identity = await task_service._actor(session, ActionType.VIEW, member_channel="web")
    with permission_scope(user, member_grants=workspace_grants(identity[2])):
        await task_service._task(session, subscription.task_id, identity)
        if not _permits(identity, "digestrun", ActionType.CREATE):
            raise PermissionError("digest_create_denied")
        yield identity


async def _analyses(session, subscription, identity, cutoff):
    # Identity receipts, rather than a numeric high-water filter, preserve late
    # analyses and overlapping runs. last_analysis_id is informational only.
    delivered = set()
    batches = await session.scalars(
        select(DigestSubscriptionBatch).where(
            DigestSubscriptionBatch.tenant_id == subscription.tenant_id,
            DigestSubscriptionBatch.subscription_id == subscription.id,
            DigestSubscriptionBatch.status == "sent",
        )
    )
    for batch in batches:
        delivered.update(batch.analysis_ids)
    ids = set()
    runs = await session.scalars(
        select(TaskRun).where(
            TaskRun.tenant_id == subscription.tenant_id,
            TaskRun.task_id == subscription.task_id,
            TaskRun.created_at <= cutoff,
            TaskRun.admitted_inputs_encrypted != "",
        )
    )
    for run in runs:
        ids.update(ref["id"] for ref in await visible_artifacts(session, run, identity) if ref["kind"] == "analysis")
    ids -= delivered
    if not ids:
        return []
    return list(
        await session.scalars(
            select(AIAnalytics)
            .where(
                AIAnalytics.tenant_id == subscription.tenant_id,
                AIAnalytics.id.in_(ids),
                AIAnalytics.created_at <= cutoff,
            )
            .order_by(AIAnalytics.id)
        )
    )


# An in-memory comparison for one delivery attempt only. PostgreSQL gives an
# updated row a new xmin even if an operator restores the original schedule ID
# and timestamp. Never persist it as a long-lived identity or ordering key.
_SUBSCRIPTION_VERSION = literal_column("digest_subscriptions.xmin::text")


async def _claim(session, *, lock=False, _protected_fenced=False):
    from app.services.digest.native_subscriptions import native_job

    claim = current_claim()
    if (
        claim is None
        or claim.job_type != JOB_TYPE
        or claim.tenant_id != _tenant()
        or (claim.agent_task_id is None and not native_job(claim))
    ):
        raise PermissionError("subscription_claim_required")

    if lock and claim.agent_task_id is None and not _protected_fenced:
        from app.services.digest import protected_handoff

        # A protected claim must take User/workspace before Job. Others retain
        # their established lease-first claim order.
        lock = not await protected_handoff.is_native_job(session, claim.tenant_id, claim.job_id)
    query = (
        select(Job)
        .where(
            Job.status == "running",
            *JobManager._claim_predicates(Job, claim),
            Job.initiated_by_user_id.is_not_distinct_from(claim.initiated_by_user_id),
            Job.task_run_id.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    job = await session.scalar(query.with_for_update() if lock else query)
    if job is None:
        raise PermissionError("subscription_claim_lost")
    return job


def _subscription_query(job):
    return (
        select(DigestSubscription)
        .where(
            DigestSubscription.tenant_id == job.tenant_id,
            DigestSubscription.schedule_id == job.agent_task_id,
            DigestSubscription.native_epoch.is_(None),
            DigestSubscription.is_active.is_(True),
        )
        .execution_options(populate_existing=True)
    )


async def _binding(session, job, *, lock):
    if job.agent_task_id is None:
        from app.services.digest.native_subscriptions import claimed_binding

        return await claimed_binding(session, job, lock=lock)
    from app.services.digest import protected_handoff, restored_subscriptions

    sub = await restored_subscriptions.candidate(session, job, fixture=settings.DB_SCHEMA == "t12_drill")
    if sub is not None:
        return await restored_subscriptions.claimed_binding(session, job, sub, lock=lock)
    query = _subscription_query(job).add_columns(_SUBSCRIPTION_VERSION)
    selected = (await session.execute(query.with_for_update() if lock else query)).one_or_none()
    if selected is None:
        return None
    # A protected handback may have arrived while waiting for the ordinary lock.
    if protected_handoff.expects_legacy_restore(selected[0]):
        raise PermissionError(restored_subscriptions.HOLD)
    return (*selected, None, None)


async def _still_owned(session, binding, *, lock):
    """Check the same running attempt and subscription row before transport or settlement."""
    from app.services.digest.native_subscriptions import receipt_key

    claim, subscription_id, version, pinned_receipt = binding
    if current_claim() != claim:
        return None
    try:
        restored = claim.agent_task_id is not None and pinned_receipt is not None
        job = await _claim(session, lock=lock and not restored)
        current = await _binding(session, job, lock=lock)
    except PermissionError:
        return None
    if current is None:
        return None
    sub, current_version, receipt, _ = current
    if (sub.id, current_version, receipt_key(receipt)) == (subscription_id, version, pinned_receipt):
        return sub
    return None


async def handle_subscription(_payload):
    """Use the claimed legacy schedule or durable native receipt, never payload IDs."""
    if delivery_paused(JOB_TYPE):
        return {"status": "skipped", "reason": "scheduled_delivery_paused"}
    from app.services.digest.builder import _summarize, period_bounds
    from app.services.digest.delivery_outcomes import DeliveryFailure
    from app.services.digest.job_delivery import publish_checkpoint
    from app.services.digest.native_subscriptions import bound_batch, receipt_key
    from app.services.digest.render import render_digest
    from app.services.digest.snapshot_factory import create_snapshot_in_session

    binding = None
    run_id = batch_id = None
    build_content = build_cost = build_window = None
    try:
        async with async_session_maker() as session, session.begin():
            # Native reservations bind both rows in one transaction. Legacy
            # selection preserves the original schedule-lock behavior.
            job = await _claim(session, lock=current_claim() is not None and current_claim().agent_task_id is None)
            selected = await _binding(session, job, lock=True)
            if selected is None:
                raise PermissionError("subscription_unavailable")
            subscription, version, receipt, occurrence = selected
            binding = (current_claim(), subscription.id, version, receipt_key(receipt))
            cutoff = occurrence.due_at if occurrence is not None else job.created_at
            async with _principal(session, subscription) as identity:
                if receipt is None:
                    batch = await session.scalar(
                        select(DigestSubscriptionBatch)
                        .where(
                            DigestSubscriptionBatch.tenant_id == job.tenant_id,
                            DigestSubscriptionBatch.subscription_id == subscription.id,
                            DigestSubscriptionBatch.status.in_(("pending", "failed")),
                        )
                        .order_by(DigestSubscriptionBatch.id)
                        .limit(1)
                    )
                else:
                    batch = await bound_batch(session, subscription, receipt, occurrence)
                    if batch is not None and batch.status in {"sent", "skipped"}:
                        return {"status": batch.status, "batch_id": batch.id}

                rows = await _analyses(session, subscription, identity, cutoff)
                if batch is None:
                    start, end = (
                        occurrence.window
                        if occurrence is not None
                        else period_bounds(subscription.period, job.created_at.date())
                    )
                    if receipt is None:
                        batch = await session.scalar(
                            select(DigestSubscriptionBatch).filter_by(
                                tenant_id=job.tenant_id,
                                subscription_id=subscription.id,
                                period_start=start,
                                period_end=end,
                            )
                        )
                        if batch is not None:
                            return {"status": batch.status, "batch_id": batch.id}
                    batch = DigestSubscriptionBatch(
                        tenant_id=job.tenant_id,
                        subscription_id=subscription.id,
                        period_start=start,
                        period_end=end,
                        analysis_ids=[row.id for row in rows],
                        status="pending" if rows else "skipped",
                    )
                    session.add(batch)
                    await session.flush()
                    if receipt is not None:
                        receipt.batch_id = batch.id
                    if not rows:
                        subscription.last_error = None
                        return {"status": "skipped", "batch_id": batch.id}
                    brief = "\n\n".join(
                        f"Анализ #{row.id}\n{json.dumps(row.summary_data, ensure_ascii=False)}" for row in rows
                    )
                    data = {
                        "title": "Рассылка задачи",
                        "period_start": start,
                        "period_end": end,
                        "brief": brief,
                        "coverage_note": "Сохранённые доступные анализы задачи; полнота сбора не гарантируется.",
                    }
                    summary, info = None, {}
                    if receipt is None:
                        # No model failure can suppress the deterministic brief.
                        from app.core.personal_catalog_context import catalog_execution_scope, without_catalog_access
                        from app.services.billing.payer import resolve_scheduled_task_payer

                        try:
                            payer = await resolve_scheduled_task_payer(
                                task_id=subscription.schedule_id, tenant_id=subscription.tenant_id
                            )
                            scope = catalog_execution_scope(payer.user_id)
                        except Exception:
                            scope = without_catalog_access()
                        try:
                            with scope:
                                summary, info = await _summarize(data)
                        except Exception:
                            summary, info = None, {}
                    build_content = render_digest(data, summary)
                    build_cost = info.get("cost")
                    build_window = (start, end)
                    snapshot = await create_snapshot_in_session(
                        session,
                        content=build_content,
                        period=subscription.period,
                        period_start=start,
                        period_end=end,
                        llm_cost=info.get("cost"),
                    )
                    batch.run_id, batch.generation = snapshot.run_id, snapshot.generation
                elif not set(batch.analysis_ids).issubset({row.id for row in rows}):
                    raise PermissionError("subscription_analysis_access_changed")
                batch_id, run_id, generation = batch.id, batch.run_id, batch.generation
                binding = (current_claim(), subscription.id, version, receipt_key(receipt))

        # Snapshot is durable BEFORE transport. Per-part checkpoint commits survive
        # crashes; uncertain sends stop for review rather than replaying HTTP.
        async def alive():
            try:
                async with async_session_maker() as check, check.begin():
                    current = await _still_owned(check, binding, lock=False)
                    if current is None:
                        raise PermissionError("subscription_unavailable")
                    async with _principal(check, current) as identity:
                        visible = await _analyses(check, current, identity, cutoff)
                        if not set(batch.analysis_ids).issubset({row.id for row in visible}):
                            raise PermissionError("subscription_analysis_access_changed")
            except PermissionError as error:
                if receipt is not None:
                    # A provable pre-HTTP refusal is not an uncertain send.
                    raise DeliveryFailure("subscription_occurrence_access_changed") from error
                raise

        result = await publish_checkpoint(run_id, generation, alive)
        async with async_session_maker() as session, session.begin():
            subscription = await _still_owned(session, binding, lock=True)
            if subscription is None:
                raise PermissionError("subscription_unavailable")
            batch = await session.scalar(
                select(DigestSubscriptionBatch)
                .where(
                    DigestSubscriptionBatch.tenant_id == _tenant(),
                    DigestSubscriptionBatch.id == batch_id,
                )
                .with_for_update()
            )
            run = await session.scalar(
                select(DigestRun).where(DigestRun.tenant_id == _tenant(), DigestRun.id == run_id)
            )
            batch.status = run.status = "sent" if result["status"] == "sent" else "failed"
            batch.error = run.error = subscription.last_error = (
                None if batch.status == "sent" else "delivery_requires_retry_or_review"
            )
            if batch.status == "sent":
                subscription.last_sent_at = datetime.now(timezone.utc)
                subscription.last_analysis_id = max(batch.analysis_ids)
        return {**result, "batch_id": batch_id}
    except Exception as error:
        known_errors = {
            "subscription_analysis_access_changed",
            "subscription_principal_unavailable",
            "digest_create_denied",
            "subscription_unavailable",
            "subscription_claim_lost",
            "subscription_occurrence_unavailable",
            "subscription_occurrence_access_changed",
            "subscription_occurrence_requires_review",
            "subscription_occurrence_unbound_history",
            "digest_restored_occurrence_requires_review",
        }
        reason = str(error) if str(error) in known_errors else "subscription_delivery_unavailable"
        if binding is not None:
            async with async_session_maker() as session, session.begin():
                subscription = await _still_owned(session, binding, lock=True)
                if subscription is not None:
                    subscription.last_error = reason
                    if run_id is not None:
                        failed_run = await session.scalar(
                            select(DigestRun).where(
                                DigestRun.tenant_id == _tenant(),
                                DigestRun.id == run_id,
                            )
                        )
                        failed_batch = await session.scalar(
                            select(DigestSubscriptionBatch).where(
                                DigestSubscriptionBatch.tenant_id == _tenant(),
                                DigestSubscriptionBatch.id == batch_id,
                            )
                        )
                        if failed_batch is not None and failed_batch.status != "sent":
                            failed_batch.status, failed_batch.error = "failed", reason
                            failed_run.status, failed_run.error = "failed", reason
                    elif build_window is not None:
                        # Snapshot validation can fail before any transport (for
                        # example no active targets). Retain failure/cost evidence
                        # even though its build transaction rolled back.
                        session.add(
                            DigestRun(
                                tenant_id=_tenant(),
                                period=subscription.period,
                                period_start=build_window[0],
                                period_end=build_window[1],
                                channel="auto",
                                status="failed",
                                content=build_content,
                                llm_cost=build_cost,
                                error=reason,
                            )
                        )
        raise
