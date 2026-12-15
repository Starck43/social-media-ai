"""One independent queue cursor per explicitly transferred maintenance schedule."""

import hashlib
import json
import logging

from sqlalchemy import literal, select, text, union_all

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass
from app.jobs.recovery_policy import outcome_unconfirmed
from app.models import AgentTask, Job, Tenant
from app.models.audit.action_audit_event import ActionAuditEvent
from app.models.managers.job_manager import JobManager
from app.models.scheduling.agent_task import MaintenanceSchedule
from app.tasks.bootstrap import DEFAULT_TASKS
from app.tasks.cron import next_run_at
from app.tasks.maintenance_due import has_due_work

logger = logging.getLogger(__name__)

# Explicit allowlist. Newly added defaults do not become eligible automatically.
SYSTEM_NAMES = frozenset(
    {
        "hourly-learn",
        "weekly-reflect",
        "comms-outbox-dispatch",
        "document-approvals-expire",
        "planner-reminders-dispatch",
        "comms-email-sync",
        "calendar-sync",
        "planner-events-daily",
    }
)


def definition_hash(name):
    if name not in SYSTEM_NAMES:
        raise ValueError("not a system schedule")
    return hashlib.sha256(json.dumps([name, *DEFAULT_TASKS[name]], sort_keys=True).encode()).hexdigest()


async def has_maintenance_schedules(db):
    return await db.scalar(
        text("SELECT to_regclass(format('%I.maintenance_schedules', CAST(:schema AS text))) IS NOT NULL"),
        {"schema": settings.DB_SCHEMA},
    )


async def check_guards(db):
    guards = await db.scalar(
        text("""
        SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_proc p ON p.oid=t.tgfoid AND p.pronamespace=n.oid
        WHERE n.nspname=:schema AND p.proname='fence_maintenance_schedule'
        AND t.tgenabled IN ('O','A') AND current_setting('session_replication_role')='origin'
        AND ((t.tgname='maintenance_admission_fence' AND c.relname='jobs')
          OR (t.tgname='maintenance_legacy_fence' AND c.relname='agent_tasks'))
    """),
        {"schema": settings.DB_SCHEMA},
    )
    if guards != 2:
        raise RuntimeError("maintenance guard missing")


def awaiting_first_run(cursor):
    return cursor.last_job_id is None and cursor.last_run_at is None


async def previous_job(db, cursor, *, full_history=False):
    """Require one matching admission before advancing or restoring a cursor."""
    if cursor.last_job_id is None or cursor.last_run_at is None:
        return None
    _, kind, payload = DEFAULT_TASKS[cursor.name]
    query = (
        select(Job, ActionAuditEvent)
        .join(ActionAuditEvent, (ActionAuditEvent.job_id == Job.id) & (ActionAuditEvent.tenant_id == Job.tenant_id))
        .where(
            Job.id == cursor.last_job_id,
            Job.tenant_id == cursor.tenant_id,
            Job.job_type == kind,
            Job.agent_task_id.is_(None),
            Job.task_run_id.is_(None),
            Job.initiated_by_user_id.is_(None),
            ActionAuditEvent.action == "scheduling.task_admit",
        )
        .execution_options(populate_existing=True)
    )
    if not full_history:
        # The two server defaults share transaction time. Bound each poll by the tenant/time index.
        query = query.where(ActionAuditEvent.occurred_at == Job.created_at)
    rows = (await db.execute(query.limit(2))).all()
    if len(rows) != 1:
        return None
    job, event = rows[0]
    if (
        job.payload != payload
        or event.occurred_at != job.created_at
        or event.actor_kind != "scheduler"
        or event.actor_id != "scheduler"
        or event.resource_kind != "agent_task"
        or event.resource_id != str(cursor.legacy_id)
        or event.outcome != "succeeded"
    ):
        return None
    return job


def settled(job):
    return job is not None and job.status in ("done", "failed") and not outcome_unconfirmed(job.error)


async def _admit(tenant_id, legacy_id, expected, now, zone):
    async with async_session_maker() as db, db.begin():
        await JobManager.lock_source_admission(db, tenant_id)
        schedule = await db.scalar(
            select(MaintenanceSchedule)
            .where(
                MaintenanceSchedule.tenant_id == tenant_id,
                MaintenanceSchedule.legacy_id == legacy_id,
                MaintenanceSchedule.enabled.is_(True),
                MaintenanceSchedule.next_run_at == expected,
                MaintenanceSchedule.next_run_at <= now,
            )
            .with_for_update()
        )
        if schedule is None or not await db.scalar(select(Tenant.is_active).where(Tenant.id == tenant_id)):
            return False
        if definition_hash(schedule.name) != schedule.definition_hash:
            raise ValueError("maintenance definition changed")
        cron, kind, payload = DEFAULT_TASKS[schedule.name]
        await check_guards(db)
        alias = await db.scalar(
            select(AgentTask.id)
            .where(
                AgentTask.tenant_id == tenant_id,
                AgentTask.id == legacy_id,
                AgentTask.name == schedule.name,
                AgentTask.is_active.is_(False),
                AgentTask.next_run_at.is_(None),
            )
            .with_for_update()
        )
        if alias is None:
            raise ValueError("maintenance alias changed")
        if not awaiting_first_run(schedule):
            previous = await previous_job(db, schedule)
            if previous is not None and previous.status in ("pending", "running"):
                return False
            if not settled(previous):
                raise ValueError("maintenance outcome requires reconciliation")
        next_fire = next_run_at(cron, zone, after=now)
        if not await has_due_work(db, kind, tenant_id, now):
            # No admission or receipt. The next poll includes every overdue row,
            # even when its writer committed after this transaction's probe.
            schedule.next_run_at = next_fire
            return False
        job = await JobManager().enqueue(
            job_type=kind, payload=dict(payload), tenant_id=tenant_id, run_at=now, session=db
        )
        await ActionAuditEvent.objects.record_success(
            session=db,
            actor_kind="scheduler",
            actor_id="scheduler",
            action="scheduling.task_admit",
            resource_kind="agent_task",
            resource_id=legacy_id,
            job_id=job.id,
        )
        schedule.last_run_at = now
        schedule.last_job_id = job.id
        schedule.next_run_at = next_fire
    return True


def due_schedules(tenant_id, now):
    # In a valid tenant the unique (tenant_id, name) key bounds the entire
    # set. Only a full window can hide registered work behind unknown names.
    cursor = MaintenanceSchedule
    due = select(cursor.legacy_id, cursor.next_run_at, cursor.name).where(
        cursor.tenant_id == tenant_id, cursor.enabled.is_(True), cursor.next_run_at <= now
    )
    names = sorted(SYSTEM_NAMES)
    window = (
        due.order_by(cursor.next_run_at, cursor.legacy_id).limit(literal(len(names) + 1, literal_execute=True)).cte()
    )
    overflow = select(1).select_from(window).offset(len(names)).exists()
    known = select(window).where(window.c.name.in_(names), ~overflow)
    drift = (
        select(window)
        .where(window.c.name.not_in(names))
        .order_by(window.c.next_run_at, window.c.legacy_id)
        .limit(1)
        .subquery()
    )
    # Point lookups avoid an unbounded generic IN scan on a skewed tenant.
    fallback = [due.where(overflow, cursor.name == name) for name in names]
    batch = union_all(known, *fallback, select(drift)).subquery()
    return select(batch.c.legacy_id, batch.c.next_run_at).order_by(
        batch.c.name.in_(names).desc(), batch.c.next_run_at, batch.c.legacy_id
    )


async def tick_maintenance(tenant_id, now, zone):
    """Use the existing poller. Pre-migration workspaces have no transferred cursors."""
    if type(tenant_id) is not int or tenant_id <= 0 or is_bypass() or current_tenant_id() != tenant_id:
        raise PermissionError("maintenance requires the owning workspace")
    stats = {"due": 0, "enqueued": 0, "failed": 0}
    async with async_session_maker() as db:
        if not await has_maintenance_schedules(db):
            return stats
        due = (await db.execute(due_schedules(tenant_id, now))).all()
    stats["due"] = len(due)
    for legacy_id, expected in due:
        try:
            if await _admit(tenant_id, legacy_id, expected, now, zone):
                stats["enqueued"] += 1
        except Exception:
            logger.exception("maintenance admission failed tenant_id=%s legacy_id=%s", tenant_id, legacy_id)
            stats["failed"] += 1
    return stats


async def memory_schedule_id(job):
    """Recover the original payer lookup key only for a live scheduler claim."""
    from app.jobs.claim_outcomes import JobClaim

    if (
        job.job_type not in {"learn", "reflect"}
        or job.initiated_by_user_id is not None
        or job.agent_task_id is not None
        or current_tenant_id() != job.tenant_id
        or is_bypass()
        or job.status != "running"
    ):
        return None
    async with async_session_maker() as db:
        if not await has_maintenance_schedules(db):
            return None
        schedule = (
            await db.scalars(
                select(MaintenanceSchedule)
                .join(AgentTask, AgentTask.id == MaintenanceSchedule.legacy_id)
                .join(Tenant, Tenant.id == MaintenanceSchedule.tenant_id)
                .where(
                    Tenant.is_active.is_(True),
                    MaintenanceSchedule.tenant_id == job.tenant_id,
                    MaintenanceSchedule.enabled.is_(True),
                    MaintenanceSchedule.last_job_id == job.id,
                    MaintenanceSchedule.name.in_(("hourly-learn", "weekly-reflect")),
                    AgentTask.tenant_id == job.tenant_id,
                    AgentTask.name == MaintenanceSchedule.name,
                    AgentTask.is_active.is_(False),
                    AgentTask.next_run_at.is_(None),
                )
            )
        ).one_or_none()
        if schedule is None or schedule.definition_hash != definition_hash(schedule.name):
            return None
        stored = await previous_job(db, schedule)
        if (
            stored is None
            or stored.status != "running"
            or JobClaim.capture(stored) != JobClaim.capture(job)
            or stored.payload != job.payload
        ):
            return None
        return schedule.legacy_id
