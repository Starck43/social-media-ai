"""Provision missing workspace defaults at runtime startup, preserving existing owners."""

from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.permissions import service_permission_scope
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models import AgentTask, Tenant
from app.models.managers.agent_task_manager import AgentTaskManager
from app.models.scheduling.agent_task import MaintenanceSchedule
from app.tasks.cron import next_run_at, resolve_tz

tasks = AgentTaskManager()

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
    from app.tasks.maintenance import check_guards, definition_hash, has_maintenance_schedules

    if type(tenant_id) is not int or tenant_id <= 0 or current_tenant_id() != tenant_id or is_bypass():
        raise PermissionError("Default schedules require the owning workspace")
    async with async_session_maker() as db, db.begin():
        workspace = await db.scalar(select(Tenant).where(Tenant.id == tenant_id).with_for_update(key_share=True))
        if workspace is None or not workspace.is_active:
            return 0
        existing = await db.scalars(
            select(AgentTask.name).where(AgentTask.tenant_id == tenant_id, AgentTask.name.in_(tuple(DEFAULT_TASKS)))
        )
        missing = DEFAULT_TASKS.keys() - set(existing)
        if not missing:
            return 0

        maintenance = await has_maintenance_schedules(db)
        if maintenance:
            await check_guards(db)
            orphan = await db.scalar(
                select(MaintenanceSchedule.legacy_id).where(
                    MaintenanceSchedule.tenant_id == tenant_id, MaintenanceSchedule.name.in_(missing)
                )
            )
            if orphan is not None:
                raise RuntimeError("Maintenance cursor missing its identity alias")
        tz = resolve_tz(workspace)
        for name, (cron_expr, job_type, payload) in DEFAULT_TASKS.items():
            if name not in missing:
                continue
            due = next_run_at(cron_expr, tz)
            with service_permission_scope("agenttask", "create"):
                alias = await tasks.create(
                    session=db,
                    name=name,
                    cron_expr=cron_expr,
                    job_type=job_type,
                    payload=payload,
                    is_active=not maintenance,
                    next_run_at=None if maintenance else due,
                )
            if maintenance:
                db.add(
                    MaintenanceSchedule(
                        tenant_id=tenant_id,
                        legacy_id=alias.id,
                        name=name,
                        definition_hash=definition_hash(name),
                        enabled=True,
                        next_run_at=due,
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
