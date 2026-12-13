"""One reviewed schedule at a time. Mutations restricted to the private P22-T12 drill."""

import argparse
import asyncio
import hashlib
import json

from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import AgentAction, AgentTask, DigestRun, DigestSubscription, Job, Source, Tenant
from app.models.managers.job_manager import JobManager
from app.models.planner import LegacyTaskId
from app.models.scheduling.agent_task import MaintenanceSchedule, agent_task_sources
from app.services.planner.legacy_migration import AGENT_NAMESPACE
from app.tasks.bootstrap import DEFAULT_TASKS
from app.tasks.maintenance import SYSTEM_NAMES, definition_hash
from scripts.rehearse_task_fence import _check_target
from scripts.task_cutover import _schema


async def _snapshot(db, tenant, task):
    if any(type(value) is not int or value <= 0 for value in (tenant, task)):
        raise ValueError("invalid scope")
    row = await db.scalar(
        select(AgentTask)
        .where(AgentTask.tenant_id == tenant, AgentTask.id == task)
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise ValueError("schedule not found")
    cursor = await db.get(MaintenanceSchedule, task, populate_existing=True)
    if cursor is not None and (cursor.tenant_id != tenant or cursor.name != row.name):
        raise ValueError("maintenance identity conflict")
    workspace = await db.get(Tenant, tenant, populate_existing=True)
    linked = await db.scalar(
        select(
            select(agent_task_sources).where(agent_task_sources.c.agent_task_id == task).exists()
            | select(Source.id).where(Source.owner_task_id == task).exists()
            | select(AgentAction.id).where(AgentAction.agent_task_id == task).exists()
            | select(DigestRun.id).where(DigestRun.agent_task_id == task).exists()
            | select(DigestSubscription.id).where(DigestSubscription.schedule_id == task).exists()
            | select(LegacyTaskId.id)
            .where(LegacyTaskId.legacy_namespace == AGENT_NAMESPACE, LegacyTaskId.legacy_id == task)
            .exists()
        )
    )
    busy = await db.scalar(
        select(select(Job.id).where(Job.agent_task_id == task, Job.status.not_in(("done", "failed"))).exists())
    )
    eligible = (
        workspace.is_active
        and not linked
        and row.name in SYSTEM_NAMES
        and DEFAULT_TASKS[row.name] == (row.cron_expr, row.job_type, row.payload)
        and not row.dry_run
        and row.trigger_config in (None, {})
        and all(
            value is None
            for value in (
                row.launch_key,
                row.launch_fingerprint,
                row.launch_job_id,
                row.trigger_type,
                row.action_type,
                row.rate_limit_per_hour,
                row.cooldown_seconds,
                row.agent_scenario_id,
            )
        )
    )
    job = None
    if cursor is not None:
        eligible = (
            eligible
            and not row.is_active
            and row.next_run_at is None
            and cursor.definition_hash == definition_hash(row.name)
        )
        if cursor.last_job_id is not None:
            job = await db.scalar(
                select(Job)
                .where(
                    Job.id == cursor.last_job_id,
                    Job.tenant_id == tenant,
                    Job.job_type == row.job_type,
                    Job.agent_task_id.is_(None),
                )
                .execution_options(populate_existing=True)
            )
            busy = busy or job is None or job.status not in ("done", "failed")
    elif row.next_run_at is None:
        eligible = False
    current = cursor or row
    state = {
        "tenant_id": tenant,
        "legacy_id": task,
        "system_name": row.name if row.name in SYSTEM_NAMES else None,
        "eligible": eligible,
        "busy": busy,
        "owner": "maintenance" if cursor else "legacy",
        "enabled": cursor.enabled if cursor else row.is_active,
        "next_run_at": current.next_run_at.isoformat() if current.next_run_at else None,
        "last_job_id": cursor.last_job_id if cursor else None,
        "status": job.status if job else row.last_status,
    }
    raw = json.dumps([state, str(row.updated_at), workspace.timezone, str(current.last_run_at)], sort_keys=True)
    state["watermark"] = hashlib.sha256(raw.encode()).hexdigest()
    return state, row, cursor, job


async def inspect_schedule(db, tenant, task):
    return (await _snapshot(db, tenant, task))[0]


async def transfer(db, tenant, task, expected, *, rollback=False):
    await _check_target(db)
    s = _schema()
    await db.execute(text("SET LOCAL lock_timeout='2s'"))
    await JobManager.lock_source_admission(db, tenant)
    tables = (
        "agent_tasks",
        "maintenance_schedules",
        "jobs",
        "agent_task_sources",
        "sources",
        "bot_actions",
        "digest_runs",
        "digest_subscriptions",
        "legacy_task_ids",
    )
    await db.execute(
        text("LOCK TABLE " + ", ".join(f"{s}.{name}" for name in tables) + " IN SHARE ROW EXCLUSIVE MODE NOWAIT")
    )
    guards = await db.scalar(text(f"""
        SELECT count(*) FROM pg_trigger WHERE tgenabled IN ('O','A')
        AND tgfoid = '{s}.fence_maintenance_schedule()'::regprocedure
        AND ((tgname='maintenance_admission_fence' AND tgrelid='{s}.jobs'::regclass)
        OR (tgname='maintenance_legacy_fence' AND tgrelid='{s}.agent_tasks'::regclass))
    """))
    if guards != 2:
        raise RuntimeError("maintenance guard missing")
    state, row, cursor, job = await _snapshot(db, tenant, task)
    if state["watermark"] != expected:
        raise ValueError("schedule changed")
    if state["busy"]:
        raise ValueError("schedule busy")
    if not state["eligible"] or rollback != (cursor is not None):
        raise ValueError("ineligible schedule or wrong authority")
    if rollback:
        await db.delete(cursor)
        await db.flush()
        row.is_active = cursor.enabled
        row.next_run_at = cursor.next_run_at
        if job is not None:
            row.last_run_at = job.finished_at or cursor.last_run_at
            row.last_status = "ok" if job.status == "done" else "failed"
            row.last_error = job.error
    else:
        cursor = MaintenanceSchedule(
            tenant_id=tenant,
            legacy_id=task,
            name=row.name,
            definition_hash=definition_hash(row.name),
            enabled=row.is_active,
            next_run_at=row.next_run_at,
        )
        row.is_active = False
        row.next_run_at = None
        await db.flush()
        db.add(cursor)
    await db.flush()


async def _run(args):
    with tenant_scope(args.tenant_id):
        async with async_session_maker() as db, db.begin():
            await _check_target(db)
            if args.action != "inspect":
                await transfer(db, args.tenant_id, args.task_id, args.watermark, rollback=args.action == "restore")
            return await inspect_schedule(db, args.tenant_id, args.task_id)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "transfer", "restore"))
    parser.add_argument("--tenant-id", type=int, required=True)
    parser.add_argument("--task-id", type=int, required=True)
    parser.add_argument("--watermark")
    print(json.dumps(asyncio.run(_run(parser.parse_args())), sort_keys=True))
