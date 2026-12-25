"""Reversibly park only reviewed synthetic schedules on the T85 private cluster."""

import builtins
from contextlib import asynccontextmanager, contextmanager

import pytest
from sqlalchemy import event, text

from app.core.database import async_engine, async_session_maker
from app.tasks.maintenance import check_guards
from scripts.inspect_legacy_tasks import SCHEDULE_FOREIGN_KEYS, storage_dependencies
from scripts.rehearse_task_fence import _check_target
from scripts.transfer_system_schedule import inspect_schedule


@contextmanager
def observed_sql():
    """Capture statement text only, without parameters or changing execution."""
    statements = []

    def observe(_connection, _cursor, statement, *_args):
        statements.append(statement)

    engine = async_engine.sync_engine
    event.listen(engine, "before_cursor_execute", observe)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", observe)


@contextmanager
def observed_schedule_imports(*, managers=False):
    """Record requests for the old model without changing any import result."""
    watched = {"AgentTask", "agent_task_sources"}
    if managers:
        watched.add("AgentTaskManager")
    imports = []
    original_import = builtins.__import__

    def observe(name, globals=None, locals=None, fromlist=(), level=0):
        if managers and name.rsplit(".", 1)[-1] == "agent_task_manager":
            imports.append(name)
        elif (name.startswith("app.models") or name == "scheduling.agent_task") and watched.intersection(
            fromlist or ()
        ):
            imports.append(name)
        return original_import(name, globals, locals, fromlist, level)

    with pytest.MonkeyPatch.context() as trace:
        trace.setattr(builtins, "__import__", observe)
        yield imports


@asynccontextmanager
async def without_schedules(
    *,
    alias: tuple[int, int] | None = None,
    seal: bool = False,
    sources: bool = False,
    scenarios: bool = False,
    launches: bool = False,
):
    # Keep FK targets intact for rollback. No CASCADE and no replacing a
    # backup. PostgreSQL moves owned sequences and indexes with each table.
    async with async_session_maker() as db, db.begin():
        await _check_target(db)
        await db.execute(text("SET LOCAL lock_timeout = '2s'"))
        await check_guards(db)
        await db.execute(text("CREATE SCHEMA t101_hold"))
        await db.execute(
            text("LOCK TABLE t12_drill.agent_tasks, t12_drill.agent_task_sources IN ACCESS EXCLUSIVE MODE")
        )
        if alias is None:
            if await db.scalar(text("SELECT EXISTS (SELECT FROM t12_drill.agent_tasks)")):
                raise RuntimeError("Expected an empty disposable legacy store")
        else:
            tenant, task = alias
            if await db.scalar(text("SELECT count(*) FROM t12_drill.agent_tasks")) != 1:
                raise RuntimeError("Expected one reviewed alias")
            state = await inspect_schedule(db, tenant, task)
            if state["owner"] != "maintenance" or not state["eligible"] or state["busy"]:
                raise RuntimeError("Expected a settled transferred alias")
        if launches:
            if not seal:
                raise ValueError("Launch drill requires sealed jobs")
            await db.execute(
                text("ALTER TABLE t12_drill.agent_tasks ADD CONSTRAINT t101_no_launch CHECK (launch_job_id IS NULL)")
            )
        if scenarios:
            if not seal:
                raise ValueError("Scenario drill requires sealed jobs")
            await db.execute(
                text(
                    "ALTER TABLE t12_drill.agent_tasks ADD CONSTRAINT t101_no_scenario CHECK (agent_scenario_id IS NULL)"
                )
            )
        if sources:
            if not seal:
                raise ValueError("Source drill requires sealed jobs")
            await db.execute(
                text("ALTER TABLE t12_drill.sources ADD CONSTRAINT t101_no_owner CHECK (owner_task_id IS NULL)")
            )
            await db.execute(
                text("ALTER TABLE t12_drill.agent_task_sources ADD CONSTRAINT t101_no_links CHECK (false)")
            )
        if seal:
            await db.execute(
                text(
                    "ALTER TABLE t12_drill.jobs ADD CONSTRAINT t101_jobs_without_schedules CHECK (agent_task_id IS NULL)"
                )
            )
        await db.execute(text("ALTER TABLE t12_drill.agent_task_sources SET SCHEMA t101_hold"))
        await db.execute(text("ALTER TABLE t12_drill.agent_tasks SET SCHEMA t101_hold"))
    try:
        async with async_session_maker() as db:
            if seal:
                assert await check_guards(db) is False
            else:
                with pytest.raises(RuntimeError, match="maintenance guard missing"):
                    await check_guards(db)
            for name in ("agent_tasks", "agent_task_sources"):
                assert await db.scalar(text("SELECT to_regclass(:name) IS NULL"), {"name": f"t12_drill.{name}"})
        yield
    finally:
        async with async_session_maker() as db, db.begin():
            await _check_target(db)
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            await db.execute(text("ALTER TABLE t101_hold.agent_tasks SET SCHEMA t12_drill"))
            await db.execute(text("ALTER TABLE t101_hold.agent_task_sources SET SCHEMA t12_drill"))
            if launches:
                await db.execute(text("ALTER TABLE t12_drill.agent_tasks DROP CONSTRAINT t101_no_launch"))
            if scenarios:
                await db.execute(text("ALTER TABLE t12_drill.agent_tasks DROP CONSTRAINT t101_no_scenario"))
            if sources:
                await db.execute(text("ALTER TABLE t12_drill.agent_task_sources DROP CONSTRAINT t101_no_links"))
                await db.execute(text("ALTER TABLE t12_drill.sources DROP CONSTRAINT t101_no_owner"))
            if seal:
                await db.execute(text("ALTER TABLE t12_drill.jobs DROP CONSTRAINT t101_jobs_without_schedules"))
            await db.execute(text("DROP SCHEMA t101_hold"))
            await check_guards(db)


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


async def contract_schedules(db):
    """Physical removal inside a rollback-only private savepoint."""
    await _contract(db)


async def rehearse_settled_alias(tenant, task, watermark):
    """Observe one transferred synthetic receipt without exposing a committable session."""
    from app.models import MaintenanceSchedule
    from app.tasks.maintenance import previous_job

    async with async_session_maker() as db:
        point = await db.begin_nested()
        try:
            cursor_id = await _contract(db, reviewed=(tenant, task, watermark))
            cursor = await db.get(MaintenanceSchedule, cursor_id, populate_existing=True)
            job = await previous_job(db, cursor, full_history=True)
            assert cursor.tenant_id == tenant and cursor.legacy_id == task and cursor.legacy_receipt
            assert job is not None and job.status == "done" and job.run_at == cursor.last_run_at
            return cursor.id, job.id, cursor.next_run_at
        finally:
            await point.rollback()


async def _lock_store(db, reviewed, *, for_dump=False):
    """Block writers during pg_dump and recheck before taking the exclusive DDL lock."""
    if not db.in_nested_transaction():
        raise RuntimeError("Expected private savepoint")
    await _check_target(db)
    await db.execute(text("SET LOCAL lock_timeout = '2s'"))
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
    assert await check_guards(db) is False
    return cursor_id


async def observe_private_restart():
    """Optionally wait for the disposable cluster owner, never restart a server here.

    With pytest -s, the owner waits for the ready line, restarts its private
    cluster and writes one R byte to stdin. Always verify the database itself.
    """
    import asyncio
    import os
    import select
    import sys

    expected = os.environ.get("T101_RESTART_REHEARSAL")
    if not expected:
        return

    async def identity():
        async with async_session_maker() as db:
            await _check_target(db)
            assert await check_guards(db) is False
            assert (await storage_dependencies(db))["stores"] == 0
            return (await db.execute(text("""
                SELECT current_database(), oid, (pg_control_system()).system_identifier,
                       current_setting('unix_socket_directories'), current_setting('port'),
                       pg_postmaster_start_time()
                FROM pg_database WHERE datname = current_database()
            """))).one()

    before = await identity()
    if expected != before[0] or expected != os.environ.get("T101_COMMIT_REHEARSAL"):
        raise RuntimeError("restart requires the named contraction clone")
    await async_engine.dispose()
    print("\nT101 ready for private restart", flush=True)
    ready, _, _ = await asyncio.to_thread(select.select, [sys.stdin], [], [], 60)
    if not ready or os.read(sys.stdin.fileno(), 1) != b"R":
        raise RuntimeError("private restart acknowledgment missing")
    after = await identity()
    assert after[:-1] == before[:-1], "different cluster or database after restart"
    assert after[-1] > before[-1], "postgresql did not restart"


@asynccontextmanager
async def committed_contraction(*, reviewed=None):
    """Restore only empty stores or a separately authorized synthetic planner alias."""
    import os
    import re
    import subprocess

    await async_engine.dispose()
    async with async_session_maker() as db, db.begin():
        await _check_target(db)
        name, host, port, user = (await db.execute(text("""
            SELECT current_database(), current_setting('unix_socket_directories'),
                   current_setting('port'), current_user
        """))).one()
        if (
            os.environ.get("T101_COMMIT_REHEARSAL") != name
            or not re.fullmatch(r"t101ca_ca[0-9]+", name)
            or not host.startswith("/")
            or "," in host
        ):
            raise RuntimeError("named disposable clone required")
        # No inherited libpq service, search path, database, or host override.
        env = dict(PATH=os.environ["PATH"], PGHOST=host, PGPORT=port, PGUSER=user, PGDATABASE=name)
        if reviewed is not None:
            if os.environ.get("T101_SETTLED_REHEARSAL") != name:
                raise RuntimeError("settled alias rehearsal requires separate opt-in")
            tenant, _, _ = reviewed
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            slug = await db.scalar(text("SELECT slug FROM t12_drill.tenants WHERE id=:id FOR SHARE"), {"id": tenant})
            if not re.fullmatch(r"plan-[a-f0-9]{32}-0", slug or ""):
                raise RuntimeError("synthetic planner workspace required")
        if await db.scalar(text("SELECT to_regnamespace('t101_hold') IS NOT NULL")):
            raise RuntimeError("unexpected parked schedule store")
        async with db.begin_nested():
            await _lock_store(db, reviewed, for_dump=True)
            # Preserve owned sequences, indexes and triggers. Jobs, audit and
            # maintenance cursors stay live and must never be overwritten.
            dump = subprocess.run(
                ["pg_dump", "-w", "-Fc", "-t", "t12_drill.agent_tasks", "-t", "t12_drill.agent_task_sources"],
                env=env,
                stdout=subprocess.PIPE,
                check=True,
                timeout=30,
            ).stdout
            await _contract(db, reviewed=reviewed)
    try:
        await async_engine.dispose()
        async with async_session_maker() as db:
            assert await check_guards(db) is False
            assert (await storage_dependencies(db))["stores"] == 0
        yield
    finally:
        await async_engine.dispose()
        subprocess.run(
            ["pg_restore", "-w", "-1", "-d", name],
            input=dump,
            env=env,
            check=True,
            timeout=30,
        )
        async with async_session_maker() as db, db.begin():
            await _check_target(db)
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            for table, *_ in _RETIRED_TRIGGERS:
                await db.execute(text(f"DROP TRIGGER a_t101_retired ON t12_drill.{table}"))
            await db.execute(text("DROP TRIGGER b_t101_receipt ON t12_drill.personal_llm_dispatches"))
            for function in ("t101_check_receipt", "t101_refuse_legacy"):
                await db.execute(text(f"DROP FUNCTION t12_drill.{function}() RESTRICT"))
            for table, seal in _SEALS.items():
                column, fk, action = SCHEDULE_FOREIGN_KEYS[table]
                on_delete = {"n": "SET NULL", "a": "NO ACTION"}[action]
                await db.execute(
                    text(
                        f"ALTER TABLE t12_drill.{table} DROP CONSTRAINT {seal}, ADD CONSTRAINT {fk} "
                        f"FOREIGN KEY ({column}) REFERENCES t12_drill.agent_tasks(id) ON DELETE {on_delete}"
                    )
                )
        await async_engine.dispose()
        async with async_session_maker() as db:
            assert await check_guards(db) is True
            assert (await storage_dependencies(db))["catalog_matches"]
