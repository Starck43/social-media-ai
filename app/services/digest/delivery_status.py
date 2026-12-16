"""Read-only subscription status, after the caller's task visibility check."""

from datetime import datetime

from sqlalchemy import and_, func, select

from app.core.config import settings
from app.models import DigestRun, DigestSubscriptionBatch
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
    rows = await session.execute(
        select(batch, DigestRun.status)
        .join(candidates, candidates.c.batch_id == batch.id)
        .outerjoin(DigestRun, and_(DigestRun.id == batch.run_id, DigestRun.tenant_id == tenant_id))
        .where(batch.tenant_id == tenant_id, candidates.c.ordinal == 1)
    )
    return {item.subscription_id: (item, run_status) for item, run_status in rows}


def outcome(subscription, latest, visible_ids):
    if latest is None:
        return None, None
    batch, run_status = latest
    if (
        (batch.tenant_id, batch.subscription_id) != (subscription.tenant_id, subscription.id)
        or not isinstance(batch.analysis_ids, list)
        or any(type(item) is not int for item in batch.analysis_ids)
        or not set(batch.analysis_ids).issubset(visible_ids)
    ):
        return None, None
    if batch.status == "sent" and batch.analysis_ids and run_status == "sent" and subscription.last_sent_at:
        return "sent", subscription.last_sent_at
    if batch.status == "skipped" and not batch.analysis_ids and batch.run_id is None:
        return "skipped", batch.created_at
    if batch.status in {"failed", "pending"}:
        return "verify", batch.created_at
    return None, None
