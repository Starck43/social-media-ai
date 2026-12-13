"""One independent queue cursor per explicitly transferred maintenance schedule."""

import hashlib
import json
import logging

from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models import Job, Tenant
from app.models.audit.action_audit_event import ActionAuditEvent
from app.models.managers.job_manager import JobManager
from app.models.scheduling.agent_task import MaintenanceSchedule
from app.tasks.bootstrap import DEFAULT_TASKS
from app.tasks.cron import next_run_at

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
        if schedule.last_job_id is not None:
            previous = await db.scalar(
                select(Job)
                .where(Job.tenant_id == tenant_id, Job.id == schedule.last_job_id, Job.job_type == kind)
                .with_for_update()
            )
            if previous is None or previous.status not in ("done", "failed"):
                return False
        next_fire = next_run_at(cron, zone, after=now)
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


async def tick_maintenance(tenant_id, now, zone):
    """Use the existing poller. Pre-migration workspaces have no transferred cursors."""
    if type(tenant_id) is not int or tenant_id <= 0 or is_bypass() or current_tenant_id() != tenant_id:
        raise PermissionError("maintenance requires the owning workspace")
    stats = {"due": 0, "enqueued": 0, "failed": 0}
    async with async_session_maker() as db:
        if not await db.scalar(
            text("SELECT to_regclass(format('%I.maintenance_schedules', CAST(:schema AS text))) IS NOT NULL"),
            {"schema": settings.DB_SCHEMA},
        ):
            return stats
        due = (
            await db.execute(
                select(MaintenanceSchedule.legacy_id, MaintenanceSchedule.next_run_at).where(
                    MaintenanceSchedule.tenant_id == tenant_id,
                    MaintenanceSchedule.enabled.is_(True),
                    MaintenanceSchedule.next_run_at <= now,
                )
            )
        ).all()
    stats["due"] = len(due)
    for legacy_id, expected in due:
        try:
            if await _admit(tenant_id, legacy_id, expected, now, zone):
                stats["enqueued"] += 1
        except Exception:
            logger.exception("maintenance admission failed tenant_id=%s legacy_id=%s", tenant_id, legacy_id)
            stats["failed"] += 1
    return stats
