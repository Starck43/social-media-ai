"""Provision missing workspace defaults at runtime startup, preserving existing owners."""

from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models import Tenant
from app.models.scheduling.maintenance import MaintenanceSchedule
from app.tasks.cron import next_run_at, resolve_tz
from app.tasks.schedule_storage import require_retired_storage

# Inspection only. Source work requires an explicit user task.
RETIRED_SOURCE_DEFAULTS = {
    "hourly-collect": ("0 * * * *", "collect", {}),
    "daily-analyze": ("0 9 * * *", "analyze", {}),
}

DEFAULT_TASKS = {
    # Learning loop: learn fires only after enough new chat turns;
    # reflect keeps memory clean once a week (both cheap when idle).
    "hourly-learn": ("30 * * * *", "learn", {"min_messages": 8}),
    "weekly-reflect": ("0 5 * * 1", "reflect", {}),
    "comms-outbox-dispatch": ("* * * * *", "comms.outbox.dispatch", {}),
    "document-approvals-expire": ("* * * * *", "documents.approvals.expire", {}),
    "planner-reminders-dispatch": ("* * * * *", "planner.reminders.dispatch", {}),
    "comms-email-sync": ("*/15 * * * *", "comms.email.sync", {}),
    "calendar-sync": ("*/5 * * * *", "calendar.sync", {}),
    "planner-events-daily": ("0 6 * * *", "planner.events.daily", {}),
}


async def ensure_default_tasks(tenant_id: int) -> int:
    """Create missing default tasks for one workspace. Returns how many were added.

    Must be called inside `tenant_scope(tenant_id)`.
    """
    from app.models.managers.job_manager import valid_job_key
    from app.tasks.maintenance import definition_hash, has_maintenance_schedules

    if type(tenant_id) is not int or tenant_id <= 0 or current_tenant_id() != tenant_id or is_bypass():
        raise PermissionError("Default schedules require the owning workspace")
    async with async_session_maker() as db, db.begin():
        workspace = await db.scalar(select(Tenant).where(Tenant.id == tenant_id).with_for_update())
        if workspace is None or not workspace.is_active:
            return 0
        if not await has_maintenance_schedules(db):
            raise RuntimeError("Install the maintenance schema before startup")
        if not valid_job_key(tenant_id) or not valid_job_key(current_tenant_id()):
            raise PermissionError("Job history requires the selected workspace")
        await require_retired_storage(db, allow_parked=True)
        cursors = (
            await db.scalars(
                select(MaintenanceSchedule).where(
                    MaintenanceSchedule.tenant_id == tenant_id, MaintenanceSchedule.name.in_(tuple(DEFAULT_TASKS))
                )
            )
        ).all()
        if any(row.definition_hash != definition_hash(row.name) for row in cursors):
            raise RuntimeError("Maintenance identity conflict")
        missing = DEFAULT_TASKS.keys() - {row.name for row in cursors}
        tz = resolve_tz(workspace)
        for name in sorted(missing):
            db.add(
                MaintenanceSchedule(
                    tenant_id=tenant_id,
                    name=name,
                    definition_hash=definition_hash(name),
                    enabled=True,
                    next_run_at=next_run_at(DEFAULT_TASKS[name][0], tz),
                )
            )
        return len(missing)


async def ensure_all_default_tasks() -> dict[str, int]:
    """Run the bootstrap for every active workspace (startup path)."""
    result: dict[str, int] = {}
    for tenant in await Tenant.objects.filter(is_active=True):
        with tenant_scope(tenant.id):
            result[tenant.slug] = await ensure_default_tasks(tenant.id)
    return result
