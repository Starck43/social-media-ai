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

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models.scheduling.maintenance import MaintenanceSchedule
from app.tasks.maintenance import check_guards, previous_job
from app.tasks.schedule_storage import require_schedule_storage
from scripts.inspect_legacy_tasks import SCHEDULE_FOREIGN_KEYS, execution_hold_counts, storage_dependencies
from scripts.rehearse_task_fence import _check_target
from scripts.transfer_system_schedule import inspect_schedule

# Reviewed synthetic inventory. A changed default set requires a new review.
_TRANSFERS = 16
_DISPOSABLE = 4

# Drop only these reviewed constraints. Unexpected dependencies must abort RESTRICT.
_SEALS = {
    "jobs": "t101_jobs_without_schedules",
    "social_sources": "t101_no_owner",
    "bot_actions": "t101_no_action",
    "digest_runs": "t101_no_run",
    "digest_subscriptions": "t101_no_subscription",
}


_RETIRED_TRIGGERS = (
    ("social_sources", "INSERT OR UPDATE OF owner_task_id", "WHEN (NEW.owner_task_id IS NOT NULL)"),
    ("task_billing_payers", "INSERT", ""),
    ("llm_dispatch_receipts", "INSERT", "WHEN (NEW.agent_task_id IS NOT NULL)"),
    ("personal_llm_dispatches", "INSERT", "WHEN (NEW.agent_task_id IS NOT NULL)"),
)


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


async def _lock_catalog(db, aliases, cursors, *, for_dump=False):
    mode = "SHARE ROW EXCLUSIVE" if for_dump else "ACCESS EXCLUSIVE"
    await db.execute(
        text(
            "LOCK TABLE t12_drill.agent_tasks, t12_drill.agent_task_sources, "
            f"t12_drill.maintenance_schedules IN {mode} MODE"
        )
    )
    if not await check_guards(db):
        raise RuntimeError("Schedule storage dependencies changed")
    for table, expected in (("agent_tasks", aliases), ("agent_task_sources", 0), ("maintenance_schedules", cursors)):
        if await db.scalar(text(f"SELECT count(*) FROM t12_drill.{table}")) != expected:
            if not aliases:
                if for_dump:
                    raise RuntimeError("expected empty schedule store")
                raise RuntimeError("Expected empty synthetic schedules and links")
            raise RuntimeError("Unexpected schedules or links alongside reviewed alias")
    if not (await storage_dependencies(db))["catalog_matches"]:
        raise RuntimeError("Schedule storage dependencies changed")


async def _platform_access(db):
    """Pin owner access in this database without reading login or password fields.

    PostgreSQL row versions change even on a password-only update. A rewrite
    or restore also invalidates the inspection, so inspect again on that copy.
    An empty synthetic installation can have no assigned platform owner.
    """
    await db.execute(text("""
        LOCK TABLE t12_drill.users, t12_drill.roles, t12_drill.tenant_users,
                   t12_drill.workspace_roles, t12_drill.tenants, t12_drill.user_credentials IN SHARE MODE NOWAIT
    """))
    rows = await db.execute(text("""
        SELECT u.id, u.xmin::text, u.ctid::text, u.is_active, u.role_id,
               m.id, m.xmin::text, m.ctid::text, m.tenant_id, m.role_id, m.is_active,
               w.codename, t.is_active
          FROM t12_drill.users u JOIN t12_drill.roles r ON r.id = u.role_id
          LEFT JOIN t12_drill.tenant_users m ON m.user_id = u.id
          LEFT JOIN t12_drill.workspace_roles w ON w.id = m.role_id
          LEFT JOIN t12_drill.tenants t ON t.id = m.tenant_id
         WHERE r.codename = 'superuser'
         ORDER BY u.id, m.id
    """))
    # Token rotation between inspection and handoff is expected. Pin the
    # credential identity and owner without selecting secrets or OAuth metadata.
    credentials = await db.execute(text("""
        SELECT c.id, c.user_id, c.platform, c.kind, c.is_active
          FROM t12_drill.user_credentials c JOIN t12_drill.users u ON u.id = c.user_id
          JOIN t12_drill.roles r ON r.id = u.role_id
         WHERE r.codename = 'superuser'
         ORDER BY c.id
    """))
    return [tuple(row) for row in rows], [tuple(row) for row in credentials]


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


async def _retire_schedule_guards(db):
    """Keep the remaining triggers and their identities, including non-task billing checks."""
    from scripts.schema_guards import GUARD_FUNCTIONS

    reject = "RAISE EXCEPTION 'Retired schedule reference' USING ERRCODE='23514';"
    dispatch = GUARD_FUNCTIONS["check_personal_llm_dispatch_account"]
    # This prefix validates receipt identity, account, initiator, membership and admin probes.
    prefix, separator, _ = dispatch.partition("IF NEW.agent_task_id IS NOT NULL THEN")
    if not separator:
        raise RuntimeError("Unexpected personal dispatch guard")
    bodies = {
        "check_personal_llm_dispatch_account": f"{prefix}{separator} {reject} END IF; RETURN NEW; END;",
        "check_task_billing_payer_consent": f"BEGIN {reject} END;",
        "fence_maintenance_schedule": f"BEGIN IF NEW.agent_task_id IS NOT NULL THEN {reject} END IF; RETURN NEW; END;",
        "guard_task_binding": """
            BEGIN
                IF TG_OP='UPDATE' AND NEW.tenant_id<>OLD.tenant_id THEN
                    RAISE EXCEPTION 'Workspace ownership is immutable' USING ERRCODE='23514';
                END IF;
                RETURN NEW;
            END;""",
    }
    for name, body in bodies.items():
        current = await db.scalar(
            text("""
                SELECT prosrc FROM pg_proc
                 WHERE pronamespace='t12_drill'::regnamespace AND proname=:name
                   AND pronargs=0 AND prorettype='trigger'::regtype
                   AND NOT prosecdef AND prolang = (SELECT oid FROM pg_language WHERE lanname='plpgsql')
            """),
            {"name": name},
        )
        expected = GUARD_FUNCTIONS[name].replace("{s}", "t12_drill")
        if not current or current.replace('"t12_drill".', "t12_drill.").split() != expected.split():
            raise RuntimeError("Schedule storage dependencies changed")
        body = body.replace("{s}", "t12_drill")
        await db.execute(
            text(
                f"CREATE OR REPLACE FUNCTION t12_drill.{name}() RETURNS trigger "
                f"LANGUAGE plpgsql AS $guard$ {body} $guard$"
            )
        )


async def _drop_locked_storage(db):
    """Only after locking and checking the complete inventory in the private drill."""
    await _start_removal(db)
    access = await _platform_access(db)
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
    await _retire_schedule_guards(db)
    await db.execute(text("DROP TABLE t12_drill.agent_task_sources RESTRICT"))
    await db.execute(text("DROP TABLE t12_drill.agent_tasks RESTRICT"))
    if (await storage_dependencies(db))["routine_leads"] or await check_guards(db, allow_parked=False) is not False:
        raise RuntimeError("Schedule storage was not fully removed")
    if await _platform_access(db) != access:
        raise RuntimeError("platform access changed")


async def _require_synthetic_workspace(db, tenant):
    await db.execute(text("SET LOCAL lock_timeout = '2s'"))
    slug = await db.scalar(text("SELECT slug FROM t12_drill.tenants WHERE id=:id FOR SHARE"), {"id": tenant})
    if not re.fullmatch(r"plan-[a-f0-9]{32}-0", slug or ""):
        raise RuntimeError("synthetic planner workspace required")


async def _retained_native_holds(db):
    """Count only one-to-one terminal pairs. Neither side authorizes a retry."""
    from app.jobs.recovery_policy import OPERATOR_CANCELLED_ERROR, OUTCOME_UNCONFIRMED_PREFIX
    from app.models import Job
    from app.models.planner import TaskRun
    from app.services.task_run_admission import CANONICAL_JOB_TYPE

    job, run = Job.__table__, TaskRun.__table__
    unknown = (run.c.status == "unknown") & job.c.error.startswith(OUTCOME_UNCONFIRMED_PREFIX)
    cancelled = (run.c.status == "cancelled") & (job.c.error == OPERATOR_CANCELLED_ERROR)
    # Use the full locked inventory, including workspaces outside the caller's scope.
    return (
        await db.execute(
            select(func.count(), func.count().filter(unknown))
            .select_from(job.join(run, job.c.task_run_id == run.c.id))
            .where(
                job.c.tenant_id == run.c.tenant_id,
                job.c.id == run.c.job_id,
                job.c.initiated_by_user_id == run.c.principal_id,
                job.c.job_type == CANONICAL_JOB_TYPE,
                job.c.agent_task_id.is_(None),
                job.c.status == "failed",
                job.c.finished_at.is_not(None),
                run.c.admitted_inputs_encrypted != "",
                unknown | cancelled,
            )
        )
    ).one()


async def _require_disposition(db, *, rollback_only=False):
    # The operator has a disposition only for empty stores or the one reviewed
    # planner alias. History drills separately exercise retained references.
    await db.execute(text("""
        LOCK TABLE t12_drill.jobs, t12_drill.task_runs, t12_drill.legacy_task_ids, t12_drill.task_links,
                   t12_drill.morning_brief_writers, t12_drill.digest_subscription_occurrences,
                   t12_drill.task_billing_payers, t12_drill.llm_attempts, t12_drill.llm_dispatch_receipts,
                   t12_drill.personal_llm_dispatches IN SHARE MODE NOWAIT
    """))
    # A detached job can still be provisioning sources or consuming a
    # replay snapshot. Keep the drain stable until the DDL is rolled back.
    holds = (await db.execute(execution_hold_counts(None))).one()
    # The rollback-only command can retain native history under both table
    # locks. Never subtract these holds from the operator or transfer audit.
    if holds.open_jobs or holds.open_runs:
        raise RuntimeError("undrained execution")
    if (holds.unconfirmed_jobs or holds.unknown_runs) and (
        not rollback_only or await _retained_native_holds(db) != (holds.unconfirmed_jobs, holds.unknown_runs)
    ):
        raise RuntimeError("undrained execution")
    if await db.scalar(text("""
        SELECT EXISTS (SELECT FROM t12_drill.legacy_task_ids WHERE legacy_namespace = 'agent')
            OR EXISTS (SELECT FROM t12_drill.task_links WHERE legacy_namespace = 'agent')
            OR EXISTS (SELECT FROM t12_drill.morning_brief_writers)
            OR EXISTS (SELECT FROM t12_drill.digest_subscription_occurrences)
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
            await _require_disposition(db, rollback_only=True)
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
    from app.tasks.bootstrap import RETIRED_SOURCE_DEFAULTS
    from app.tasks.maintenance import SYSTEM_NAMES, definition_hash, matches_system_definition

    if is_bypass() or current_tenant_id() is not None:
        raise ValueError("invalid scope")
    async with async_session_maker() as db:
        outer = await db.begin_nested()
        try:
            await _start_removal(db)
            cursors = await db.scalar(text("SELECT count(*) FROM t12_drill.maintenance_schedules"))
            await _lock_catalog(db, _TRANSFERS + _DISPOSABLE, cursors)
            await _require_disposition(db, rollback_only=True)
            schedules = (await db.execute(text("SELECT * FROM t12_drill.agent_tasks"))).all()
            mapped = (
                await db.execute(text("SELECT * FROM t12_drill.maintenance_schedules WHERE legacy_id IS NOT NULL"))
            ).all()
            owners = {row.legacy_id: row for row in mapped}
            remaining = {row.tenant_id: SYSTEM_NAMES.union(RETIRED_SOURCE_DEFAULTS) for row in schedules}
            if len(owners) != _TRANSFERS or len(remaining) != 2:
                raise RuntimeError("unexpected restored inventory")
            for row in schedules:
                if row.is_active or not matches_system_definition(row) or row.name not in remaining[row.tenant_id]:
                    raise RuntimeError("unexpected restored schedule")
                remaining[row.tenant_id] = remaining[row.tenant_id] - {row.name}
                if row.name in SYSTEM_NAMES:
                    owner = owners.pop(row.id, None)
                    if not owner or (owner.tenant_id, owner.name, owner.definition_hash) != (
                        row.tenant_id,
                        row.name,
                        definition_hash(row.name),
                    ):
                        raise RuntimeError("unexpected maintenance owner")
            if owners or any(remaining.values()):
                raise RuntimeError("incomplete restored inventory")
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
