"""Tenant-scoped task subscriptions on the existing background queue.

Batches retain exact analysis identities and immutable per-part transport receipts.
A failed batch is resumed before newer content, including across schedule periods.
"""

import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import current_tenant_id, is_bypass
from app.jobs.progress import current_claim
from app.models import (
    AgentTask,
    AIAnalytics,
    DigestRun,
    DigestSubscription,
    DigestSubscriptionBatch,
    Job,
    User,
)
from app.models.planner import TaskRun
from app.services.planner.canonical_tasks import task_service
from app.services.task_execution_plans import _permits
from app.services.task_run_results import visible_artifacts
from app.tasks.cron import next_run_at
from app.types import ActionType

PRESETS = {"day": "0 9 * * *", "week": "0 9 * * 1", "month": "0 9 1 * *"}
JOB_TYPE = "digest.subscription"


def _tenant():
    tenant = current_tenant_id()
    if is_bypass() or type(tenant) is not int or tenant <= 0:
        raise PermissionError("explicit_workspace_required")
    return tenant


async def configure(session, task_id, period, *, timezone_name):
    """Set or pause one subscription within the editor's transaction."""
    identity = await task_service.action_actor(session, ActionType.UPDATE)
    task = await task_service._task(session, task_id, identity, lock=True)
    if period not in ("no", *PRESETS):
        raise ValueError("invalid_digest_period")
    subscription = await session.scalar(
        select(DigestSubscription)
        .where(
            DigestSubscription.tenant_id == _tenant(),
            DigestSubscription.task_id == task.id,
        )
        .with_for_update()
    )
    if period == "no":
        if subscription is not None:
            subscription.is_active = False
            schedule = await session.scalar(
                select(AgentTask)
                .where(
                    AgentTask.tenant_id == identity[0],
                    AgentTask.id == subscription.schedule_id,
                )
                .with_for_update()
            )
            schedule.is_active = False
            schedule.next_run_at = None
        return subscription
    if not _permits(identity, "digestrun", ActionType.CREATE):
        raise PermissionError("digest_create_denied")
    if subscription is None:
        schedule = AgentTask(
            tenant_id=identity[0],
            name=f"task-digest:{task.id}",
            job_type=JOB_TYPE,
            cron_expr=PRESETS[period],
            payload={},
            is_active=True,
        )
        session.add(schedule)
        await session.flush()
        subscription = DigestSubscription(
            tenant_id=identity[0],
            task_id=task.id,
            schedule_id=schedule.id,
            creator_id=identity[1],
            period=period,
            is_active=True,
        )
        session.add(subscription)
    else:
        schedule = await session.scalar(
            select(AgentTask)
            .where(
                AgentTask.tenant_id == identity[0],
                AgentTask.id == subscription.schedule_id,
            )
            .with_for_update()
        )
    from app.models import Tenant
    from app.tasks.cron import resolve_tz

    timezone_name = resolve_tz(await session.get(Tenant, identity[0]))
    changed = subscription.period != period or not subscription.is_active or schedule.next_run_at is None
    subscription.period = period
    subscription.creator_id = identity[1]
    subscription.is_active = schedule.is_active = True
    schedule.cron_expr = PRESETS[period]
    if changed:
        schedule.next_run_at = next_run_at(schedule.cron_expr, timezone_name, after=datetime.now(timezone.utc))
    await session.flush()
    return subscription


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


async def _claim(session):
    claim = current_claim()
    if claim is None or claim.job_type != JOB_TYPE or claim.tenant_id != _tenant():
        raise PermissionError("subscription_claim_required")
    from app.models.managers.job_manager import JobManager

    job = await session.scalar(
        select(Job).where(
            Job.status == "running",
            *JobManager._claim_predicates(Job, claim),
        )
    )
    if job is None:
        raise PermissionError("subscription_claim_lost")
    return job


async def handle_subscription(_payload):
    """Use the claimed schedule identity, never client subscription/job ids."""
    from app.services.digest.builder import _summarize, period_bounds
    from app.services.digest.job_delivery import publish_checkpoint
    from app.services.digest.render import render_digest
    from app.services.digest.snapshot_factory import create_snapshot_in_session

    subscription_id = None
    run_id = batch_id = None
    build_content = build_cost = build_window = None
    try:
        async with async_session_maker() as session, session.begin():
            job = await _claim(session)
            subscription = await session.scalar(
                select(DigestSubscription)
                .where(
                    DigestSubscription.tenant_id == job.tenant_id,
                    DigestSubscription.schedule_id == job.agent_task_id,
                    DigestSubscription.is_active.is_(True),
                )
                .with_for_update()
            )
            if subscription is None:
                raise PermissionError("subscription_unavailable")
            subscription_id = subscription.id
            schedule_id = job.agent_task_id
            async with _principal(session, subscription) as identity:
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
                rows = await _analyses(session, subscription, identity, job.created_at)
                if batch is None:
                    start, end = period_bounds(subscription.period, job.created_at.date())
                    batch = await session.scalar(
                        select(DigestSubscriptionBatch).where(
                            DigestSubscriptionBatch.tenant_id == job.tenant_id,
                            DigestSubscriptionBatch.subscription_id == subscription.id,
                            DigestSubscriptionBatch.period_start == start,
                            DigestSubscriptionBatch.period_end == end,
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

        # Snapshot is durable BEFORE transport. Per-part checkpoint commits survive
        # crashes; uncertain sends stop for review rather than replaying HTTP.
        async def alive():
            async with async_session_maker() as check, check.begin():
                live_job = await _claim(check)
                if live_job.agent_task_id != schedule_id:
                    raise PermissionError("subscription_claim_lost")
                current = await check.scalar(
                    select(DigestSubscription).where(
                        DigestSubscription.tenant_id == _tenant(),
                        DigestSubscription.id == subscription_id,
                        DigestSubscription.schedule_id == schedule_id,
                        DigestSubscription.is_active.is_(True),
                    )
                )
                if current is None:
                    raise PermissionError("subscription_unavailable")
                async with _principal(check, current) as identity:
                    visible = await _analyses(check, current, identity, job.created_at)
                    if not set(batch.analysis_ids).issubset({row.id for row in visible}):
                        raise PermissionError("subscription_analysis_access_changed")

        result = await publish_checkpoint(run_id, generation, alive)
        async with async_session_maker() as session, session.begin():
            live_job = await _claim(session)
            if live_job.agent_task_id != schedule_id:
                raise PermissionError("subscription_claim_lost")
            subscription = await session.scalar(
                select(DigestSubscription)
                .where(
                    DigestSubscription.tenant_id == _tenant(),
                    DigestSubscription.id == subscription_id,
                    DigestSubscription.schedule_id == schedule_id,
                )
                .with_for_update()
            )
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
        }
        reason = str(error) if str(error) in known_errors else "subscription_delivery_unavailable"
        if subscription_id is not None:
            async with async_session_maker() as session, session.begin():
                subscription = await session.scalar(
                    select(DigestSubscription).where(
                        DigestSubscription.tenant_id == _tenant(),
                        DigestSubscription.id == subscription_id,
                        DigestSubscription.schedule_id == schedule_id,
                    ).with_for_update()
                )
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
