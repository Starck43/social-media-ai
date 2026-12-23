"""One reviewed schedule at a time. Mutations restricted to the private P22-T12 drill."""

import argparse
import asyncio
import hashlib
import json

from sqlalchemy import func, select, text

from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.jobs.recovery_policy import outcome_unconfirmed
from app.models import AgentAction, AgentTask, CollectedItem, DigestRun, DigestSubscription, Job, Source, Tenant
from app.models.billing.billing import TaskBillingPayer
from app.models.managers.job_manager import JobManager
from app.models.planner import LegacyTaskId
from app.models.scheduling.agent_task import agent_task_sources
from app.models.scheduling.maintenance import MaintenanceSchedule
from app.services.billing.maintenance_payer import MEMORY_NAMES, current_consent, eligible_payer
from app.services.planner.legacy_migration import AGENT_NAMESPACE
from app.tasks.bootstrap import DEFAULT_TASKS, RETIRED_SOURCE_DEFAULTS
from app.tasks.maintenance import SYSTEM_NAMES, awaiting_first_run, check_guards, definition_hash, previous_job, settled
from app.tasks.schedule_storage import ScheduleRetired, require_schedule_storage
from scripts.rehearse_task_fence import _check_target
from scripts.task_cutover import _schema


async def _legacy_consent(db, tenant, task):
    return await db.scalar(
        select(TaskBillingPayer)
        .where(TaskBillingPayer.tenant_id == tenant, TaskBillingPayer.agent_task_id == task)
        .order_by(TaskBillingPayer.consent_version.desc())
        .limit(1)
    )


async def _snapshot(db, tenant, task):
    if any(type(value) is not int or value <= 0 for value in (tenant, task)):
        raise ValueError("invalid scope")
    if is_bypass() or current_tenant_id() != tenant:
        raise ValueError("invalid scope")
    row = await db.scalar(
        select(AgentTask)
        .where(AgentTask.tenant_id == tenant, AgentTask.id == task)
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise ValueError("schedule not found")
    cursor = await db.scalar(
        select(MaintenanceSchedule)
        .where(MaintenanceSchedule.legacy_id == task)
        .execution_options(populate_existing=True)
    )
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
    in_flight = await db.scalar(
        select(select(Job.id).where(Job.agent_task_id == task, Job.status.not_in(("done", "failed"))).exists())
    )
    errors = await db.scalars(select(Job.error).where(Job.agent_task_id == task, Job.error.is_not(None)))
    unconfirmed = sum(outcome_unconfirmed(error) for error in errors)
    busy = in_flight or bool(unconfirmed)
    retired = row.name in RETIRED_SOURCE_DEFAULTS
    definition = (RETIRED_SOURCE_DEFAULTS if retired else DEFAULT_TASKS).get(row.name)
    eligible = (
        workspace.is_active
        and not linked
        and (retired or row.name in SYSTEM_NAMES)
        and json.dumps(definition, sort_keys=True)
        == json.dumps([row.cron_expr, row.job_type, row.payload], sort_keys=True)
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
            and not retired
            and not row.is_active
            and row.next_run_at is None
            and cursor.definition_hash == definition_hash(row.name)
        )
        if eligible and not awaiting_first_run(cursor):
            job = await previous_job(db, cursor, full_history=True)
            busy = busy or not settled(job)
            if job is not None:
                unconfirmed += int(outcome_unconfirmed(job.error))
                in_flight = in_flight or job.status in ("pending", "running")
    elif row.next_run_at is None:
        eligible = False
    # Unlinked analysis can consume workspace-wide staging. Even exhausted
    # rows may be the only retained copy. Require a separate disposition.
    staged = None
    if row.name == "daily-analyze":
        staged = await db.scalar(
            select(func.count()).select_from(CollectedItem).where(CollectedItem.tenant_id == tenant)
        )
    current = cursor or row
    state = {
        "tenant_id": tenant,
        "legacy_id": task,
        "system_name": row.name if row.name in SYSTEM_NAMES else None,
        "eligible": eligible and not retired,
        "parkable": eligible and retired and row.is_active and not busy and not staged,
        "staged": staged,
        "retired_default": row.name if retired else None,
        "busy": busy,
        "unconfirmed": unconfirmed,
        "in_flight": in_flight,
        "matches_definition": eligible,
        "owner": "maintenance" if cursor else "legacy",
        "enabled": cursor.enabled if cursor else row.is_active,
        "next_run_at": current.next_run_at.isoformat() if current.next_run_at else None,
        "last_job_id": cursor.last_job_id if cursor else None,
        "status": job.status if job else row.last_status,
    }
    legacy = await _legacy_consent(db, tenant, task) if row.name in MEMORY_NAMES else None
    consent = await current_consent(db, cursor) if cursor and row.name in MEMORY_NAMES else None
    raw = json.dumps(
        [
            state,
            str(row.updated_at),
            workspace.timezone,
            str(current.last_run_at),
            cursor.id if cursor else None,
            legacy.id if legacy else None,
            consent.id if consent else None,
        ],
        sort_keys=True,
    )
    state["watermark"] = hashlib.sha256(raw.encode()).hexdigest()
    return state, row, cursor, job


async def inspect_schedule(db, tenant, task):
    await require_schedule_storage(db)
    return (await _snapshot(db, tenant, task))[0]


async def _locked_snapshot(db, tenant, task, expected, *, parking=False):
    await _check_target(db)
    # The lock set itself references both legacy tables. Keep the
    # post-lock guard check as well before accepting the watermark.
    await require_schedule_storage(db)
    s = _schema()
    await db.execute(text("SET LOCAL lock_timeout='2s'"))
    await JobManager.lock_source_admission(db, tenant)
    tables = (
        "agent_tasks",
        "maintenance_schedules",
        "task_billing_payers",
        "maintenance_consents",
        "jobs",
        "action_audit_events",
        "agent_task_sources",
        "sources",
        "bot_actions",
        "digest_runs",
        "digest_subscriptions",
        "legacy_task_ids",
    )
    if parking:
        tables += ("collected_items",)
    await db.execute(
        text("LOCK TABLE " + ", ".join(f"{s}.{name}" for name in tables) + " IN SHARE ROW EXCLUSIVE MODE NOWAIT")
    )
    await check_guards(db)
    state, row, cursor, job = await _snapshot(db, tenant, task)
    if state["watermark"] != expected:
        raise ValueError("schedule changed")
    if state["busy"]:
        raise ValueError("schedule busy")
    return state, row, cursor, job


async def park(db, tenant, task, expected):
    """Stop one reviewed implicit source schedule. Preserve the cursor, references and receipts."""
    state, row, _, _ = await _locked_snapshot(db, tenant, task, expected, parking=True)
    if not state["parkable"]:
        raise ValueError("not a parkable source default")
    row.is_active = False
    await db.flush()


async def transfer(db, tenant, task, expected, *, rollback=False):
    state, row, cursor, job = await _locked_snapshot(db, tenant, task, expected)
    if not state["eligible"] or rollback != (cursor is not None):
        raise ValueError("ineligible schedule or wrong authority")
    legacy = await _legacy_consent(db, tenant, task) if row.name in MEMORY_NAMES else None
    if rollback:
        if row.name in MEMORY_NAMES:
            consent = await current_consent(db, cursor)
            if (
                cursor.legacy_consent_id != (legacy.id if legacy else None)
                or (legacy and not await eligible_payer(db, tenant, legacy.payer_user_id))
                or (legacy and consent and (consent.revoked or consent.payer_user_id != legacy.payer_user_id))
                or (not legacy and consent and not consent.revoked)
            ):
                raise ValueError("reconcile original payer before rollback")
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
            legacy_consent_id=legacy.id if legacy else None,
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
            if args.action == "park":
                await park(db, args.tenant_id, args.task_id, args.watermark)
            elif args.action != "inspect":
                await transfer(db, args.tenant_id, args.task_id, args.watermark, rollback=args.action == "restore")
            return await inspect_schedule(db, args.tenant_id, args.task_id)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "transfer", "restore", "park"))
    parser.add_argument("--tenant-id", type=int, required=True)
    parser.add_argument("--task-id", type=int, required=True)
    parser.add_argument("--watermark")
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(_run(args)), sort_keys=True))
    except ScheduleRetired:
        raise SystemExit(
            "Legacy transfer unavailable. Review the current owner with "
            f"python -m scripts.inspect_legacy_tasks --tenant-id {args.tenant_id} --schedule-review"
        ) from None
