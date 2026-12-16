"""Read-only subscription status, after the caller's task visibility check."""

from datetime import datetime

from sqlalchemy import and_, func, select
from sqlalchemy.orm import load_only

from app.core.config import settings
from app.models import DigestRun, DigestSubscriptionBatch, Job
from app.models.notifications.digest_subscription import DigestSubscriptionOccurrence
from app.services.digest.subscription_occurrence import DigestOccurrence
from app.services.digest.subscriptions import JOB_TYPE, PRESETS


def timing(subscription, alias, *, owner, timezone_name):
    """Expose a current planned run or a separately labeled dormant cursor."""
    if not subscription.is_active:
        return "paused", None, None
    if (
        alias is None
        or alias.tenant_id != subscription.tenant_id
        or alias.id != subscription.schedule_id
        or alias.job_type != JOB_TYPE
        or alias.name != f"task-digest:{subscription.task_id}"
        or not timezone_name
        or subscription.period not in PRESETS
        or alias.cron_expr != PRESETS[subscription.period]
    ):
        return "unavailable", None, None
    if subscription.native_epoch is not None:
        if alias.is_active or alias.next_run_at is not None or subscription.native_timezone != timezone_name:
            return "unavailable", None, None
        try:
            saved = DigestOccurrence(subscription.period, subscription.native_timezone, subscription.native_due_at)
        except ValueError:
            return "unavailable", None, None
        # No global native producer is registered, even in a fixture with its flag on.
        return "staged", None, saved.due_at if owner else None
    next_run = alias.next_run_at
    if not settings.SCHEDULER_ENABLED:
        return "off", None, None
    if not alias.is_active or not isinstance(next_run, datetime) or next_run.utcoffset() is None:
        return "unavailable", None, None
    try:
        DigestOccurrence(subscription.period, timezone_name, next_run)
    except ValueError:
        return "unavailable", None, None
    return "active", next_run, None


async def latest_batches(session, tenant_id, owned_subscription_ids):
    """One newest record per authorized subscription, independent of the history page cap."""
    if not owned_subscription_ids:
        return {}
    batch = DigestSubscriptionBatch
    candidates = (
        select(
            batch.id.label("batch_id"),
            func.row_number()
            .over(partition_by=batch.subscription_id, order_by=(batch.created_at.desc(), batch.id.desc()))
            .label("ordinal"),
        )
        .where(batch.tenant_id == tenant_id, batch.subscription_id.in_(owned_subscription_ids))
        .subquery()
    )
    occurrence = DigestSubscriptionOccurrence
    rows = await session.execute(
        select(batch, occurrence, Job, DigestRun)
        .options(
            load_only(
                Job.id,
                Job.tenant_id,
                Job.job_type,
                Job.agent_task_id,
                Job.initiated_by_user_id,
                Job.task_run_id,
                Job.status,
                Job.finished_at,
                Job.result,
            ),
            load_only(
                DigestRun.id,
                DigestRun.tenant_id,
                DigestRun.agent_task_id,
                DigestRun.period,
                DigestRun.period_start,
                DigestRun.period_end,
                DigestRun.status,
            ),
        )
        .join(candidates, candidates.c.batch_id == batch.id)
        .outerjoin(
            occurrence,
            and_(
                occurrence.tenant_id == tenant_id,
                occurrence.subscription_id == batch.subscription_id,
                occurrence.batch_id == batch.id,
            ),
        )
        .outerjoin(Job, and_(Job.id == occurrence.job_id, Job.tenant_id == tenant_id))
        .outerjoin(DigestRun, and_(DigestRun.id == batch.run_id, DigestRun.tenant_id == tenant_id))
        .where(batch.tenant_id == tenant_id, candidates.c.ordinal == 1)
    )
    found = {}
    for item, admission, job, run in rows:
        key = item.subscription_id
        found[key] = None if key in found else (item, admission, job, run)
    return found


def outcome(subscription, latest, visible_ids, *, viewer_id):
    if latest is None or subscription.native_epoch is None or subscription.creator_id != viewer_id:
        return None, None
    batch, admission, job, run = latest
    if (
        admission is None
        or job is None
        or (batch.tenant_id, batch.subscription_id) != (subscription.tenant_id, subscription.id)
        or (
            admission.tenant_id,
            admission.subscription_id,
            admission.batch_id,
            admission.task_id,
            admission.creator_id,
            admission.schedule_id,
            admission.epoch,
            admission.period,
            admission.timezone_name,
        )
        != (
            subscription.tenant_id,
            subscription.id,
            batch.id,
            subscription.task_id,
            viewer_id,
            subscription.schedule_id,
            subscription.native_epoch,
            subscription.period,
            subscription.native_timezone,
        )
        or (job.id, job.tenant_id, job.job_type) != (admission.job_id, subscription.tenant_id, JOB_TYPE)
        or job.agent_task_id is not None
        or job.initiated_by_user_id is not None
        or job.task_run_id is not None
        or not isinstance(batch.analysis_ids, list)
        or any(type(item) is not int for item in batch.analysis_ids)
        or not set(batch.analysis_ids).issubset(visible_ids)
    ):
        return None, None
    try:
        slot = DigestOccurrence(admission.period, admission.timezone_name, admission.due_at)
    except ValueError:
        return None, None
    if slot.window != (batch.period_start, batch.period_end):
        return None, None
    if batch.status in {"failed", "pending"}:
        return "verify", batch.created_at
    if (
        job.status != "done"
        or not isinstance(job.result, dict)
        or (job.result.get("status"), job.result.get("batch_id")) != (batch.status, batch.id)
        or not isinstance(job.finished_at, datetime)
        or job.finished_at.utcoffset() is None
    ):
        return None, None
    if batch.status == "skipped" and not batch.analysis_ids and batch.run_id is None:
        return "skipped", job.finished_at
    if (
        batch.status == "sent"
        and batch.analysis_ids
        and run is not None
        and run.agent_task_id is None
        and (run.id, run.tenant_id, run.period, run.period_start, run.period_end, run.status)
        == (batch.run_id, subscription.tenant_id, admission.period, *slot.window, "sent")
    ):
        return "sent", job.finished_at
    return None, None
