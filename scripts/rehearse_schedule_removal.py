"""Rehearse schedule removal and rollback only on a disposable t12_drill socket.

Run without arguments for empty stores. For one transferred synthetic
planner schedule, pass --tenant-id, --task-id and the --watermark from
scripts.transfer_system_schedule inspect. Inspect the synthetic owner-mode
pair with --cohort A B --inspect, then repeat with --watermark instead of
--inspect to rehearse its removal. Use --restored-defaults only on a
private restore with twenty retired defaults. No result authorizes a switch.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import re
from datetime import timedelta

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models.scheduling.maintenance import MaintenanceSchedule
from app.tasks.maintenance import check_guards, previous_job
from app.tasks.schedule_storage import require_schedule_storage
from scripts.inspect_legacy_tasks import storage_dependencies
from scripts.migrations.schedule_retirement import (
    _DISPOSABLE,
    _TRANSFERS,
    _drop_locked_storage,
    _lock_catalog,
    _lock_defaults,
    _platform_access,
    _require_disposition,
)
from scripts.rehearse_task_fence import _check_target
from scripts.transfer_system_schedule import inspect_schedule


async def _start_removal(db):
    if not db.in_nested_transaction():
        raise RuntimeError("Expected private savepoint")
    await _check_target(db)
    await db.execute(text("SET LOCAL lock_timeout = '2s'"))
    if await db.scalar(text("SELECT to_regnamespace('t101_hold') IS NOT NULL")):
        raise RuntimeError("unexpected parked schedule store")
    await require_schedule_storage(db)


async def _lock_store(db, reviewed, *, for_dump=False):
    """Block writers during pg_dump and recheck before taking the exclusive DDL lock."""
    await _start_removal(db)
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
    expected = int(cursor_id is not None)
    await _lock_catalog(db, expected, expected, for_dump=for_dump)
    return cursor_id


async def _contract(db, *, reviewed=None, cohort=None):
    if cohort is None:
        cursor_id = await _lock_store(db, reviewed)
    else:
        tenants, expected = cohort
        if reviewed is not None or (await _lock_cohort(db, tenants))[0] != expected:
            raise ValueError("cohort changed")
        cursor_id = None
    await _drop_locked_storage(db)
    return cursor_id


async def _require_synthetic_workspace(db, tenant):
    await db.execute(text("SET LOCAL lock_timeout = '2s'"))
    slug = await db.scalar(text("SELECT slug FROM t12_drill.tenants WHERE id=:id FOR SHARE"), {"id": tenant})
    if not re.fullmatch(r"plan-[a-f0-9]{32}-0", slug or ""):
        raise RuntimeError("synthetic planner workspace required")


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


def _fingerprint(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


async def _cohort_owner(db, workspace):
    # DROP locks the referenced tenants table. The ordinary payer resolver opens
    # a second session that would wait on our own DDL. This fixture has exactly
    # one active web owner, who must also hold the plan.
    from app.core.config import settings
    from app.models import TenantUser, User, WorkspaceRole

    owners = (
        await db.execute(
            select(TenantUser.id, TenantUser.user_id, User.is_active)
            .join(WorkspaceRole, WorkspaceRole.id == TenantUser.role_id)
            .join(User, User.id == TenantUser.user_id)
            .where(
                TenantUser.tenant_id == workspace.id,
                TenantUser.is_active.is_(True),
                TenantUser.channel == "web",
                WorkspaceRole.codename == "owner",
            )
            .limit(2)
        )
    ).all()
    if (
        settings.PERSONAL_BILLING_ENABLED
        or len(owners) != 1
        or not owners[0].is_active
        or owners[0].user_id != workspace.plan_holder_user_id
    ):
        raise RuntimeError("unverified workspace payer")
    return owners[0].id, owners[0].user_id


async def _cohort_receipts(db, tenants):
    """Verify independent receipts and owners even while the alias tables are absent."""
    from app.models import Job, Tenant
    from app.models.audit.action_audit_event import ActionAuditEvent
    from app.tasks.maintenance import SYSTEM_NAMES, definition_hash, settled
    from scripts.inspect_legacy_tasks import _receipt

    access = await _platform_access(db)
    jobs = set()
    owners = []
    for index, tenant in enumerate(tenants):
        with tenant_scope(tenant):
            workspace = await db.get(Tenant, tenant, populate_existing=True)
            if not workspace or not workspace.is_active or not re.fullmatch(r"plan-[a-f0-9]{32}-[01]", workspace.slug):
                raise RuntimeError("synthetic workspace required")
            if index == 0:
                prefix = workspace.slug[:-1]
            if workspace.slug != prefix + str(index):
                raise RuntimeError("unmatched synthetic workspace pair")
            owners.append((tenant, workspace.slug, workspace.timezone, await _cohort_owner(db, workspace)))
            cursors = (
                await db.scalars(
                    select(MaintenanceSchedule).filter_by(tenant_id=tenant).execution_options(populate_existing=True)
                )
            ).all()
            if {cursor.name for cursor in cursors} != SYSTEM_NAMES:
                raise RuntimeError("incomplete maintenance inventory")
            for cursor in cursors:
                if (
                    not cursor.enabled
                    or cursor.definition_hash != definition_hash(cursor.name)
                    or cursor.legacy_consent_id is not None
                    or cursor.last_consent_id is not None
                ):
                    raise RuntimeError("unverified maintenance transfer")
                job = await previous_job(db, cursor, full_history=True)
                receipt = _receipt(workspace, cursor, job)
                if receipt == "awaiting_first_run":
                    if cursor.last_checked_at is not None or cursor.last_skip_reason is not None:
                        raise RuntimeError("unexpected poll history")
                elif receipt in {"done", "failed"} and settled(job):
                    if (
                        job.id in jobs
                        or cursor.last_skip_reason is not None
                        or cursor.last_checked_at not in (None, cursor.last_run_at)
                    ):
                        raise RuntimeError("unexpected maintenance history")
                    jobs.add(job.id)
                else:
                    raise RuntimeError("unsettled maintenance receipt")

    # Only the reviewed jobs and their unique scheduler events belong in this fixture.
    evidence = [owners, access]
    for model, expected in ((MaintenanceSchedule, _TRANSFERS), (Job, len(jobs)), (ActionAuditEvent, len(jobs))):
        rows = (await db.execute(select(model.__table__).order_by(model.id).limit(expected + 1))).all()
        if len(rows) != expected:
            raise RuntimeError("unexpected maintenance history")
        evidence.append([tuple(row) for row in rows])
    return _fingerprint(evidence)


async def _lock_cohort(db, tenants):
    """Hold both admission gates, transfer tables and the operator's full disposition."""
    from app.models import Tenant
    from app.models.managers.job_manager import JobManager, valid_job_key
    from app.tasks.bootstrap import RETIRED_SOURCE_DEFAULTS
    from app.tasks.cron import next_run_at, resolve_tz
    from app.tasks.maintenance import SYSTEM_NAMES
    from scripts.transfer_system_schedule import _lock_schedule_tables, _snapshot

    if (
        is_bypass()
        or current_tenant_id() is not None
        or not isinstance(tenants, tuple)
        or len(tenants) != 2
        or not all(map(valid_job_key, tenants))
        or tenants[0] == tenants[1]
    ):
        raise ValueError("invalid scope")
    await _start_removal(db)
    for tenant in sorted(tenants):
        with tenant_scope(tenant):
            await JobManager.lock_source_admission(db, tenant)
    model = await _lock_schedule_tables(db, parking=True)
    await _lock_catalog(db, _TRANSFERS + _DISPOSABLE, _TRANSFERS)
    await _require_disposition(db)
    if await db.scalar(text("SELECT EXISTS (SELECT FROM t12_drill.maintenance_consents)")):
        raise RuntimeError("unreviewed maintenance consent")
    receipts = await _cohort_receipts(db, tenants)
    inventory = []
    for tenant in tenants:
        with tenant_scope(tenant):
            zone = resolve_tz(await db.get(Tenant, tenant))
            tasks = dict((await db.execute(select(model.name, model.id).filter_by(tenant_id=tenant))).all())
            if set(tasks) != SYSTEM_NAMES.union(RETIRED_SOURCE_DEFAULTS):
                raise RuntimeError("incomplete schedule inventory")
            for name, task in sorted(tasks.items()):
                state, row, cursor, _ = await _snapshot(db, tenant, task, model)
                if (
                    not state["matches_definition"]
                    or state["busy"]
                    or state["staged"]
                    or row.is_active
                    or row.last_error is not None
                    or row.last_status is not None
                    or row.last_run_at is not None
                ):
                    raise RuntimeError("unverified schedule")
                if (name in SYSTEM_NAMES) != (cursor is not None):
                    raise RuntimeError("unverified schedule owner")
                due = (cursor or row).next_run_at
                if due is None or next_run_at(row.cron_expr, zone, after=due - timedelta(minutes=1)) != due:
                    raise RuntimeError("invalid next occurrence")
                inventory.append(state["watermark"])
    return _fingerprint((inventory, receipts)), receipts


async def rehearse_cohort(tenants: tuple[int, int], *, watermark: str | None = None):
    """Inspect the whole private pair, or verify an earlier pin and roll the removal back."""
    if watermark is not None and (not isinstance(watermark, str) or not re.fullmatch("[0-9a-f]{64}", watermark)):
        raise ValueError("invalid watermark")
    async with async_session_maker() as db:
        outer = await db.begin_nested()
        try:
            pin, receipts = await _lock_cohort(db, tenants)
            if watermark is None:
                return pin
            if watermark != pin:
                raise ValueError("cohort changed")
            removal = await db.begin_nested()
            try:
                await _contract(db, cohort=(tenants, pin))
                if await _cohort_receipts(db, tenants) != receipts:
                    raise RuntimeError("maintenance history changed")
            finally:
                await removal.rollback()
            if await _lock_cohort(db, tenants) != (pin, receipts):
                raise RuntimeError("cohort not restored")
            return pin
        finally:
            await outer.rollback()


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
            await _require_disposition(db, retain_native_history=True)
            access = await _platform_access(db)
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
            if await _platform_access(db) != access:
                raise RuntimeError("platform access not restored")
            if await _receipt_identity(db, cursor_id, reviewed) != before:
                raise RuntimeError("maintenance receipt not restored")
            return before
        finally:
            await outer.rollback()


async def rehearse_restored_defaults():
    """Exercise startup against retained history. Never commit the cutover."""
    from app.core.database import _check_startup_schema

    if is_bypass() or current_tenant_id() is not None:
        raise ValueError("invalid scope")
    async with async_session_maker() as db:
        outer = await db.begin_nested()
        try:
            await _start_removal(db)
            await _lock_defaults(db)
            access = await _platform_access(db)
            removal = await db.begin_nested()
            try:
                await _drop_locked_storage(db)
                await _check_startup_schema(await db.connection())
            finally:
                await removal.rollback()
            if not await check_guards(db) or await _platform_access(db) != access:
                raise RuntimeError("restore failed")
        finally:
            await outer.rollback()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--tenant-id", type=int)
    parser.add_argument("--task-id", type=int)
    parser.add_argument("--watermark")
    parser.add_argument("--cohort", type=int, nargs=2, metavar=("FIRST", "SECOND"))
    parser.add_argument("--inspect", action="store_true")
    parser.add_argument("--restored-defaults", action="store_true")
    args = parser.parse_args()
    try:
        if args.restored_defaults:
            if args.inspect or any(v is not None for v in (args.tenant_id, args.task_id, args.watermark, args.cohort)):
                parser.error("--restored-defaults takes no other arguments")
            asyncio.run(rehearse_restored_defaults())
            report = {"outcome": "rolled_back", "transferred": _TRANSFERS, "disposable": _DISPOSABLE}
        elif args.cohort is not None:
            if args.tenant_id is not None or args.task_id is not None or args.inspect == (args.watermark is not None):
                parser.error("provide --cohort with exactly one of --inspect or --watermark and no individual pins")
            pin = asyncio.run(rehearse_cohort(tuple(args.cohort), watermark=args.watermark))
            report = {
                "outcome": "inspected" if args.inspect else "rolled_back",
                "transferred": _TRANSFERS,
                "disposable": _DISPOSABLE,
            }
            if args.inspect:
                report["watermark"] = pin
        else:
            pins = (args.tenant_id, args.task_id, args.watermark)
            reviewed = None if all(value is None for value in pins) else pins
            if args.inspect or (reviewed is not None and None in pins):
                parser.error("provide --tenant-id, --task-id and --watermark together, or use --cohort")
            with tenant_scope(args.tenant_id):
                asyncio.run(rehearse_removal(reviewed=reviewed))
            report = {"outcome": "rolled_back", "reviewed_alias": reviewed is not None}
    except (OSError, RuntimeError, ValueError, SQLAlchemyError):
        raise SystemExit("Schedule removal rehearsal refused. Check the private target and dependencies.") from None
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    # Keep SQLAlchemy echo and bound identifiers out of both CLI streams, even with DEBUG enabled.
    logging.disable(logging.CRITICAL)
    main()
