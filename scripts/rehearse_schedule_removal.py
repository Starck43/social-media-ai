"""Rehearse schedule removal and rollback only on a disposable t12_drill socket.

Run without arguments for empty stores. For one transferred synthetic
planner schedule, pass --tenant-id, --task-id and the --watermark from
scripts.transfer_system_schedule inspect. No result authorizes a switch.
"""

import argparse
import asyncio
import json
import logging
import re

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models.scheduling.maintenance import MaintenanceSchedule
from app.tasks.maintenance import check_guards, previous_job
from app.tasks.schedule_storage import require_schedule_storage
from scripts.inspect_legacy_tasks import SCHEDULE_FOREIGN_KEYS, storage_dependencies
from scripts.rehearse_task_fence import _check_target
from scripts.transfer_system_schedule import inspect_schedule

# Drop only these reviewed constraints. Unexpected dependencies must abort RESTRICT.
_SEALS = {
    "jobs": "t101_jobs_without_schedules",
    "sources": "t101_no_owner",
    "bot_actions": "t101_no_action",
    "digest_runs": "t101_no_run",
    "digest_subscriptions": "t101_no_subscription",
}


_RETIRED_TRIGGERS = (
    ("sources", "INSERT OR UPDATE OF owner_task_id", "WHEN (NEW.owner_task_id IS NOT NULL)"),
    ("task_billing_payers", "INSERT", ""),
    ("llm_dispatch_receipts", "INSERT", "WHEN (NEW.agent_task_id IS NOT NULL)"),
    ("personal_llm_dispatches", "INSERT", "WHEN (NEW.agent_task_id IS NOT NULL)"),
)


async def _lock_store(db, reviewed, *, for_dump=False):
    """Block writers during pg_dump and recheck before taking the exclusive DDL lock."""
    if not db.in_nested_transaction():
        raise RuntimeError("Expected private savepoint")
    await _check_target(db)
    await db.execute(text("SET LOCAL lock_timeout = '2s'"))
    if await db.scalar(text("SELECT to_regnamespace('t101_hold') IS NOT NULL")):
        raise RuntimeError("unexpected parked schedule store")
    await require_schedule_storage(db)
    cursor_id = None
    if reviewed is not None:
        from app.models import Tenant
        from scripts.inspect_legacy_tasks import _receipt
        from scripts.transfer_system_schedule import _locked_snapshot

        tenant, task, expected = reviewed
        state, row, cursor, job = await _locked_snapshot(db, tenant, task, expected)
        if (
            not state["eligible"]
            or state["system_name"] != "planner-events-daily"
            or not state["enabled"]
            or cursor is None
            or not cursor.legacy_receipt
            or row.last_error is not None
            or _receipt(await db.get(Tenant, tenant), cursor, job) != "done"
        ):
            raise RuntimeError("Expected a settled planner alias with matching occurrence")
        cursor_id = cursor.id
    mode = "SHARE ROW EXCLUSIVE" if for_dump else "ACCESS EXCLUSIVE"
    await db.execute(
        text(
            "LOCK TABLE t12_drill.agent_tasks, t12_drill.agent_task_sources, "
            f"t12_drill.maintenance_schedules IN {mode} MODE"
        )
    )
    if not await check_guards(db):
        raise RuntimeError("Schedule storage dependencies changed")
    expected_rows = int(cursor_id is not None)
    for table in ("agent_tasks", "agent_task_sources", "maintenance_schedules"):
        expected = 0 if table == "agent_task_sources" else expected_rows
        if await db.scalar(text(f"SELECT count(*) FROM t12_drill.{table}")) != expected:
            if reviewed is None:
                if for_dump:
                    raise RuntimeError("expected empty schedule store")
                raise RuntimeError("Expected empty synthetic schedules and links")
            raise RuntimeError("Unexpected schedules or links alongside reviewed alias")
    if not (await storage_dependencies(db))["catalog_matches"]:
        raise RuntimeError("Schedule storage dependencies changed")
    return cursor_id


async def _contract(db, *, reviewed=None):
    cursor_id = await _lock_store(db, reviewed)
    for table, seal in _SEALS.items():
        column, fk, _ = SCHEDULE_FOREIGN_KEYS[table]
        await db.execute(
            text(f"ALTER TABLE t12_drill.{table} ADD CONSTRAINT {seal} CHECK ({column} IS NULL), DROP CONSTRAINT {fk}")
        )

    # BEFORE checks run before CHECK constraints. Reject stale requests before
    # the existing validators would dereference a missing table (42P01).
    await db.execute(text("""
        CREATE FUNCTION t12_drill.t101_refuse_legacy() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Retired schedule reference' USING ERRCODE='23514';
        END $$"""))
    for table, events, condition in _RETIRED_TRIGGERS:
        await db.execute(
            text(
                f"CREATE TRIGGER a_t101_retired BEFORE {events} ON t12_drill.{table} "
                f"FOR EACH ROW {condition} EXECUTE FUNCTION t12_drill.t101_refuse_legacy()"
            )
        )
    await db.execute(text("""
        CREATE FUNCTION t12_drill.t101_check_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS (SELECT FROM t12_drill.llm_dispatch_receipts
                       WHERE dispatch_id = NEW.dispatch_id AND tenant_id = NEW.tenant_id
                         AND agent_task_id IS NOT NULL) THEN
                RAISE EXCEPTION 'Retired schedule receipt' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$"""))
    await db.execute(text("""
        CREATE TRIGGER b_t101_receipt BEFORE INSERT ON t12_drill.personal_llm_dispatches
        FOR EACH ROW EXECUTE FUNCTION t12_drill.t101_check_receipt()"""))
    await db.execute(text("DROP TABLE t12_drill.agent_task_sources RESTRICT"))
    await db.execute(text("DROP TABLE t12_drill.agent_tasks RESTRICT"))
    if await check_guards(db, allow_parked=False) is not False:
        raise RuntimeError("Schedule storage was not fully removed")
    return cursor_id


async def _require_synthetic_workspace(db, tenant):
    await db.execute(text("SET LOCAL lock_timeout = '2s'"))
    slug = await db.scalar(text("SELECT slug FROM t12_drill.tenants WHERE id=:id FOR SHARE"), {"id": tenant})
    if not re.fullmatch(r"plan-[a-f0-9]{32}-0", slug or ""):
        raise RuntimeError("synthetic planner workspace required")


async def _require_disposition(db):
    # The operator has a disposition only for empty stores or the one reviewed
    # planner alias. History drills separately exercise retained references.
    await db.execute(text("""
        LOCK TABLE t12_drill.legacy_task_ids, t12_drill.task_links, t12_drill.morning_brief_writers,
                   t12_drill.task_billing_payers, t12_drill.llm_attempts, t12_drill.llm_dispatch_receipts,
                   t12_drill.personal_llm_dispatches IN SHARE MODE NOWAIT
    """))
    if await db.scalar(text("""
        SELECT EXISTS (SELECT FROM t12_drill.legacy_task_ids WHERE legacy_namespace = 'agent')
            OR EXISTS (SELECT FROM t12_drill.task_links WHERE legacy_namespace = 'agent')
            OR EXISTS (SELECT FROM t12_drill.morning_brief_writers)
            OR EXISTS (SELECT FROM t12_drill.task_billing_payers)
            OR EXISTS (SELECT FROM t12_drill.llm_attempts WHERE agent_task_id IS NOT NULL)
            OR EXISTS (SELECT FROM t12_drill.llm_dispatch_receipts WHERE agent_task_id IS NOT NULL)
            OR EXISTS (SELECT FROM t12_drill.personal_llm_dispatches WHERE agent_task_id IS NOT NULL)
    """)):
        raise RuntimeError("unreviewed schedule references")
    for table in _SEALS:
        column, _, _ = SCHEDULE_FOREIGN_KEYS[table]
        if await db.scalar(text(f"SELECT EXISTS (SELECT FROM t12_drill.{table} WHERE {column} IS NOT NULL)")):
            raise RuntimeError("unreviewed schedule references")


async def _receipt_identity(db, cursor_id, reviewed):
    if reviewed is None:
        return None
    tenant, task, _ = reviewed
    cursor = await db.get(MaintenanceSchedule, cursor_id, populate_existing=True)
    if cursor is None or cursor.tenant_id != tenant or cursor.legacy_id != task or not cursor.legacy_receipt:
        raise RuntimeError("maintenance identity changed")
    job = await previous_job(db, cursor, full_history=True)
    if job is None or job.status != "done" or job.run_at != cursor.last_run_at:
        raise RuntimeError("maintenance receipt changed")
    return cursor.id, job.id, cursor.next_run_at


async def rehearse_removal(*, reviewed: tuple[int, int, str] | None = None):
    """Own the session. Check the same receipt before removal, without the tables and after restoration."""
    if is_bypass():
        raise ValueError("invalid scope")
    if reviewed is not None:
        tenant, task, watermark = reviewed
        selected = current_tenant_id()
        if any(type(value) is not int or value <= 0 for value in (selected, tenant, task)) or selected != tenant:
            raise ValueError("invalid scope")
        if not isinstance(watermark, str) or not re.fullmatch("[0-9a-f]{64}", watermark):
            raise ValueError("invalid watermark")

    async with async_session_maker() as db:
        # Hold the first lock set across the DDL savepoint and restored checks.
        outer = await db.begin_nested()
        try:
            await _check_target(db)
            if reviewed is not None:
                await _require_synthetic_workspace(db, tenant)
            cursor_id = await _lock_store(db, reviewed)
            await _require_disposition(db)
            before = await _receipt_identity(db, cursor_id, reviewed)
            removal = await db.begin_nested()
            try:
                removed = await _contract(db, reviewed=reviewed)
                if removed != cursor_id or await _receipt_identity(db, cursor_id, reviewed) != before:
                    raise RuntimeError("maintenance receipt changed")
            finally:
                await removal.rollback()
            if not await check_guards(db) or not (await storage_dependencies(db))["catalog_matches"]:
                raise RuntimeError("schedule storage not restored")
            if reviewed is not None and (await inspect_schedule(db, tenant, task))["watermark"] != watermark:
                raise RuntimeError("schedule changed")
            if await _receipt_identity(db, cursor_id, reviewed) != before:
                raise RuntimeError("maintenance receipt not restored")
            return before
        finally:
            await outer.rollback()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--tenant-id", type=int)
    parser.add_argument("--task-id", type=int)
    parser.add_argument("--watermark")
    args = parser.parse_args()
    pins = (args.tenant_id, args.task_id, args.watermark)
    reviewed = None if all(value is None for value in pins) else pins
    if reviewed is not None and None in pins:
        parser.error("provide --tenant-id, --task-id and --watermark together")
    try:
        with tenant_scope(args.tenant_id):
            asyncio.run(rehearse_removal(reviewed=reviewed))
    except (OSError, RuntimeError, ValueError, SQLAlchemyError):
        raise SystemExit("Schedule removal rehearsal refused. Check the private target and dependencies.") from None
    print(json.dumps({"outcome": "rolled_back", "reviewed_alias": reviewed is not None}, sort_keys=True))


if __name__ == "__main__":
    # Keep SQLAlchemy echo and bound identifiers out of both CLI streams, even with DEBUG enabled.
    logging.disable(logging.CRITICAL)
    main()
