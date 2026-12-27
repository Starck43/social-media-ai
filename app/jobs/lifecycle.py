"""Periodic maintenance for terminal job history.

The web process and the standalone worker both call this idempotent service.
The database predicates make overlapping maintenance passes safe.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import String, and_, case, cast, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import aliased

from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models import DigestRun, DigestSubscriptionBatch, Job, Tenant
from app.models.audit.action_audit_event import ActionAuditEvent
from app.models.notifications.digest_subscription import DigestDeliveryReceipt
from app.models.scheduling.maintenance import MaintenanceSchedule

logger = logging.getLogger(__name__)
DEFAULT_SUCCESS_HOURS = 24
DEFAULT_FAILURE_HOURS = 24
MAX_RETENTION_HOURS = 8760
_REVIEW_KEYS = frozenset({"needs_review", "review_required", "operator_review", "delivery_review"})
_REVIEW_CODES = ("partial_delivery_requires_review", "digest_run_in_progress_requires_review")


def retention_policy(payload: object) -> tuple[int, int] | None:
    """Return valid job-history retention hours from a task payload."""
    if not isinstance(payload, dict) or payload.get("mode") != "job_history":
        return None
    success = payload.get("success_hours", DEFAULT_SUCCESS_HOURS)
    failure = payload.get("failure_hours", DEFAULT_FAILURE_HOURS)
    if any(type(value) is not int or not 1 <= value <= MAX_RETENTION_HOURS for value in (success, failure)):
        return None
    return success, failure


def retention_cutoff(now: datetime, status: str, policy: tuple[int, int] | None) -> datetime:
    success_hours, failure_hours = policy or (DEFAULT_SUCCESS_HOURS, DEFAULT_FAILURE_HOURS)
    if status == "done":
        return now - timedelta(hours=success_hours)
    if status == "failed":
        return now - timedelta(hours=failure_hours)
    raise ValueError("Only terminal Job statuses have a retention cutoff")


def _empty_poll(tenant_id: int, now: datetime):
    """Only exact, uneventful scheduler results qualify for shorter default history."""
    outcomes = {
        "documents.approvals.expire": {"expired": 0},
        "calendar.sync": {"status": "skipped", "runs": []},
        "comms.email.sync": {
            "job": "comms.email.sync",
            "tenant_id": tenant_id,
            "connections_synced": 0,
            "runs": [],
            "errors": [],
        },
        "comms.outbox.dispatch": {
            "job": "comms.outbox.dispatch",
            "handled": 0,
            "denied": 0,
            "uncertain": 0,
            "deferred": 0,
        },
        "planner.reminders.dispatch": {
            "reminders": {"sent": 0, "deferred": 0, "skipped": 0},
            "escalations": {"scheduled": 0, "already_escalated": 0},
            "deliveries": {"sent": 0, "blocked": 0, "unknown": 0, "deferred": 0},
        },
    }
    admissions = select(ActionAuditEvent.job_id).where(
        ActionAuditEvent.tenant_id == tenant_id,
        ActionAuditEvent.occurred_at >= now - timedelta(hours=DEFAULT_SUCCESS_HOURS),
        ActionAuditEvent.action.in_(("scheduling.task_admit", "scheduling.maintenance_admit")),
        ActionAuditEvent.actor_kind == "scheduler",
        ActionAuditEvent.resource_kind.in_(("agent_task", "maintenance_schedule")),
        ActionAuditEvent.outcome == "succeeded",
    )
    return and_(
        Job.finished_at < now - timedelta(minutes=5),
        Job.attempts == 1,
        Job.error.is_(None),
        Job.initiated_by_user_id.is_(None),
        Job.task_run_id.is_(None),
        Job.payload.cast(JSONB) == {},
        Job.id.in_(admissions),
        or_(*(and_(Job.job_type == kind, Job.result.cast(JSONB) == result) for kind, result in outcomes.items())),
    )


def _retention_delete_criteria(tenant_id: int, status: str, cutoff: datetime, *, has_cursors, default_now=None):
    """Shared safety predicates applied to both batch selection and DELETE."""
    from app.jobs.attempt_budget import ATTEMPT_BUDGET_STOP_PREFIX
    from app.jobs.recovery_policy import OPERATOR_CANCELLED_ERROR, OUTCOME_UNCONFIRMED_PREFIX

    safe_result = and_(
        *(
            or_(
                Job.result[key].as_string().is_(None),
                func.lower(Job.result[key].as_string()).notin_(("true", "1")),
            )
            for key in _REVIEW_KEYS
        ),
        *(
            or_(
                Job.result[key].as_string().is_(None),
                func.lower(Job.result[key].as_string()).notin_(_REVIEW_CODES),
            )
            for key in ("status", "error", "diagnostic_code", "delivery_status")
        ),
    )
    safe_error = or_(
        Job.error.is_(None),
        and_(
            Job.error != OPERATOR_CANCELLED_ERROR,
            Job.error != "Cancelled before start",
            ~Job.error.startswith(OUTCOME_UNCONFIRMED_PREFIX),
            ~Job.error.startswith(ATTEMPT_BUDGET_STOP_PREFIX),
            *(~func.lower(func.coalesce(Job.error, "")).contains(code) for code in _REVIEW_CODES),
        ),
    )
    expired = Job.finished_at < cutoff
    if default_now is not None:
        expired = or_(expired, _empty_poll(tenant_id, default_now))
    # A weekly cursor still needs its previous receipt long after normal history expires.
    referenced = (
        select(MaintenanceSchedule.legacy_id)
        .where(MaintenanceSchedule.tenant_id == tenant_id, MaintenanceSchedule.last_job_id == Job.id)
        .exists()
    )
    # The worker rechecks the persisted parent to authorize private source lanes.
    # Match the replay admission key as text so malformed historical JSON is harmless.
    replay = aliased(Job)
    in_use = (
        select(replay.id)
        .where(
            replay.tenant_id == tenant_id,
            replay.status.in_(("pending", "running")),
            replay.payload["retry_of_job_id"].as_string() == cast(Job.id, String),
        )
        .exists()
    )
    return (
        ~in_use,
        safe_error,
        safe_result,
        Job.tenant_id == tenant_id,
        Job.status == status,
        expired,
        ~referenced if has_cursors else True,
    )


async def _expire_batches(criteria, batch_size: int, now: datetime) -> int:
    # Replay admission locks its parent before inserting the child. Skip busy
    # parents, then recheck on a fresh READ COMMITTED snapshot while still
    # holding the selected rows (an admission may just have committed).
    candidates = (
        select(Job.id)
        .where(*criteria)
        .order_by(Job.finished_at, Job.id)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )
    total = 0
    while True:
        async with async_session_maker() as db, db.begin():
            ids = (await db.scalars(candidates)).all()
            if not ids:
                return total
            connection = await db.connection()
            if await connection.get_isolation_level() != "READ COMMITTED":
                raise RuntimeError("Job history cleanup requires READ COMMITTED isolation")
            result = await db.execute(
                delete(Job)
                .where(*criteria, Job.id.in_(ids))
                .returning(Job.id, Job.job_type)
                .execution_options(synchronize_session=False)
            )
            removed = result.all()
            count = len(removed)
            digests = [row.id for row in removed if row.job_type == "digest.canonical"]
            if digests:
                # Only active subscription deduplication needs the settled identity set.
                # Pruning drops all copies of frozen text, transport IDs and destinations.
                batches = await db.scalars(
                    select(DigestSubscriptionBatch)
                    .where(
                        DigestSubscriptionBatch.tenant_id == current_tenant_id(),
                        DigestSubscriptionBatch.delivery_job_id.in_(digests),
                    )
                    .with_for_update()
                )
                runs = []
                for batch in batches:
                    if batch.run_id is not None:
                        runs.append(batch.run_id)
                    batch.delivery_job_id = batch.run_id = batch.generation = None
                    if batch.status == "pending":
                        batch.status = "failed"
                        batch.analysis_ids = []
                await db.flush()
                if runs:
                    await db.execute(
                        delete(DigestRun).where(
                            DigestRun.tenant_id == current_tenant_id(),
                            DigestRun.id.in_(runs),
                            DigestRun.agent_task_id.is_(None),
                        )
                    )
                await db.execute(
                    update(DigestDeliveryReceipt)
                    .where(
                        DigestDeliveryReceipt.tenant_id == current_tenant_id(),
                        DigestDeliveryReceipt.job_id.in_(digests),
                        DigestDeliveryReceipt.expires_at.is_(None),
                    )
                    .values(
                        expires_at=now + timedelta(days=30),
                        state=case(
                            (DigestDeliveryReceipt.state == "pending", "hold"), else_=DigestDeliveryReceipt.state
                        ),
                    )
                )
        total += count
        if len(ids) < batch_size or count == 0:
            return total


async def cleanup_terminal_job_history(
    *, tenant_id: int | None = None, now: datetime | None = None, batch_size: int = 250
) -> int:
    """Remove expired, ordinary terminal jobs while retaining unresolved evidence.

    A valid active `prune` task with mode `job_history` configures that
    workspace's policy. The task's cron schedule does not control retention.
    """
    from app.models.managers.job_manager import valid_job_key

    if tenant_id is None and not is_bypass():
        tenant_id = current_tenant_id()
        if not valid_job_key(tenant_id):
            raise RuntimeError("Job history cleanup requires a tenant scope or trusted maintenance bypass")
    if tenant_id is not None and not valid_job_key(tenant_id):
        raise ValueError("Invalid tenant id for job history cleanup")
    if not is_bypass() and (not valid_job_key(current_tenant_id()) or current_tenant_id() != tenant_id):
        raise RuntimeError("Job history cleanup cannot cross the active tenant scope")
    now = now or datetime.now(timezone.utc)
    from app.tasks.maintenance import has_maintenance_schedules

    async with async_session_maker() as db:
        has_cursors = await has_maintenance_schedules(db)
    # Include inactive workspaces on the global maintenance pass, even with delivery disabled.
    async with async_session_maker() as db, db.begin():
        expired = delete(DigestDeliveryReceipt).where(DigestDeliveryReceipt.expires_at <= now)
        if tenant_id is not None:
            expired = expired.where(DigestDeliveryReceipt.tenant_id == tenant_id)
        await db.execute(expired)
    deleted_total = 0
    with tenant_scope(bypass=True) if tenant_id is None else tenant_scope(tenant_id):
        tenants = (
            list(await Tenant.objects.filter(is_active=True))
            if tenant_id is None
            else [await Tenant.objects.get(id=tenant_id)]
        )
        for tenant in tenants:
            if tenant is None:
                continue
            with tenant_scope(tenant.id):
                from app.tasks.schedule_storage import require_retired_storage

                async with async_session_maker() as db:
                    await require_retired_storage(db, allow_parked=True)
                for status in ("done", "failed"):
                    criteria = _retention_delete_criteria(
                        tenant.id,
                        status,
                        retention_cutoff(now, status, None),
                        has_cursors=has_cursors,
                        default_now=now if status == "done" else None,
                    )
                    deleted_total += await _expire_batches(criteria, batch_size, now)
                # Bound audit work independently of the shorter queue retention window.
                if has_cursors:
                    try:
                        await ActionAuditEvent.objects.delete_expired(now=now, retired_schedules_only=True)
                    except Exception as error:
                        logger.warning(
                            "scheduler_audit_retention_failed tenant_id=%s error=%s", tenant.id, type(error).__name__
                        )
    return deleted_total


async def reap_stale_jobs() -> int:
    """Quarantine stale claims using the existing conservative recovery policy."""
    from app.models.managers.job_manager import JobManager

    with tenant_scope(bypass=True):
        return await JobManager().reap_stale()
