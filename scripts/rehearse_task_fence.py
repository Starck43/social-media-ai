"""Workspace cutover guard for an isolated PostgreSQL rehearsal only.

Install before starting writers. Ordinary DML takes a shared row lock through
transaction end. Freezing conflicts with in-flight writes, including direct SQL.
A committed freeze survives a coordinator crash. Only the transaction selected
for reconciliation can write during that freeze.
"""

from contextlib import asynccontextmanager

from sqlalchemy import text

from app.core.config import settings
from app.core.database import async_session_maker

# DDL never interpolates a caller-supplied schema or object name.
_SCHEMA = "t12_drill"
# Direct foreign keys from unscoped tables into workspace-owned rows.
# Each tuple gives the local column, parent table and referenced column.
_INDIRECT = {
    "agent_task_sources": (("agent_task_id", "agent_tasks", "id"), ("source_id", "sources", "id")),
    "notification_receipts": (("notification_id", "notifications", "id"),),
    "workspace_connection_secrets": (("connection_id", "workspace_connections", "id"),),
    "llm_dispatch_reservation_events": (("dispatch_id", "llm_dispatch_receipts", "dispatch_id"),),
    "llm_dispatch_reservation_states": (("dispatch_id", "llm_dispatch_receipts", "dispatch_id"),),
    "personal_llm_billing_incidents": (("event_id", "llm_outcome_events", "event_id"),),
    "personal_llm_ledger_entries": (("event_id", "llm_outcome_events", "event_id"),),
    "personal_llm_reservation_states": (("latest_event_id", "llm_outcome_events", "event_id"),),
    "personal_llm_reservations": (("dispatch_id", "personal_llm_dispatches", "dispatch_id"),),
}


async def _check_target(db):
    if settings.DB_SCHEMA != _SCHEMA or not await db.scalar(
        text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''")
    ):
        raise RuntimeError("private t12_drill socket required")


async def _install(db, tenant):
    await _check_target(db)
    if type(tenant) is not int or tenant <= 0:
        raise ValueError("invalid tenant")
    await db.execute(text("SET LOCAL lock_timeout = '2s'"))
    await db.execute(text("""
        CREATE TABLE t12_drill.cutover_guard (
            tenant_id integer PRIMARY KEY REFERENCES t12_drill.tenants(id),
            frozen boolean NOT NULL DEFAULT false,
            operator_xid xid8,
            epoch timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """))
    await db.execute(text("INSERT INTO t12_drill.cutover_guard(tenant_id) VALUES (:tenant)"), {"tenant": tenant})
    await db.execute(text("""
        CREATE FUNCTION t12_drill.lock_cutover() RETURNS void LANGUAGE plpgsql AS $$
        DECLARE
            guard t12_drill.cutover_guard%ROWTYPE;
        BEGIN
            SELECT * INTO STRICT guard FROM t12_drill.cutover_guard FOR SHARE NOWAIT;
            IF guard.operator_xid IS DISTINCT FROM pg_current_xact_id()
                AND (guard.frozen OR transaction_timestamp() <= guard.epoch) THEN
                RAISE EXCEPTION 'workspace fenced' USING ERRCODE = '55P03';
            END IF;
            RETURN;
        END $$
    """))
    await db.execute(text("""
        CREATE FUNCTION t12_drill.check_cutover() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM t12_drill.lock_cutover();
            RETURN NULL;
        END $$
    """))
    # AFTER checks see final row images, including changes by BEFORE triggers.
    tables = set(await db.scalars(text("""
        SELECT table_name FROM information_schema.columns
        WHERE table_schema='t12_drill' AND column_name='tenant_id' AND table_name <> 'cutover_guard'
    """)))
    if not {"agent_tasks", "jobs", "tasks", "task_bindings", "task_runs", "planner_tasks"} <= tables:
        raise RuntimeError("incomplete workspace schema")
    tables.update(_INDIRECT)
    tables.add("tenants")
    for table in sorted(tables):
        if not table.isidentifier() or not table.isascii():
            raise ValueError("unexpected relation")
        column = "id" if table == "tenants" else "tenant_id"
        function = "check_cutover"
        if table in _INDIRECT:
            affected = " OR ".join(
                f"EXISTS (SELECT FROM t12_drill.{parent} "
                f"WHERE {key} IN (OLD.{fk}, NEW.{fk}) AND tenant_id = {tenant})"
                for fk, parent, key in _INDIRECT[table]
            )
            function = f"check_{table}"
            # PostgreSQL WHEN clauses cannot contain a subquery.
            await db.execute(text(f"""
                CREATE FUNCTION t12_drill.{function}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF {affected} THEN
                        PERFORM t12_drill.lock_cutover();
                    END IF;
                    RETURN NULL;
                END $$
            """))
        for event, condition in (
            ("INSERT", f"NEW.{column} = {tenant}"),
            ("DELETE", f"OLD.{column} = {tenant}"),
            ("UPDATE", f"OLD.{column} = {tenant} OR NEW.{column} = {tenant}"),
        ):
            when = "" if table in _INDIRECT else f"WHEN ({condition})"
            await db.execute(text(f"""
                CREATE TRIGGER t12_{event} AFTER {event} ON t12_drill."{table}"
                FOR EACH ROW {when} EXECUTE FUNCTION t12_drill.{function}()
            """))
    return tables


@asynccontextmanager
async def rehearsal_guard(tenant):
    """Attach the guard only to the disposable schema, then remove our exact objects."""
    async with async_session_maker() as db, db.begin():
        tables = await _install(db, tenant)
    try:
        yield tables
    finally:
        async with async_session_maker() as db, db.begin():
            await _check_target(db)
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            for table in sorted(tables):
                for event in ("INSERT", "DELETE", "UPDATE"):
                    await db.execute(text(f'DROP TRIGGER t12_{event} ON t12_drill."{table}"'))
            for name in (*_INDIRECT, "cutover"):
                await db.execute(text(f"DROP FUNCTION t12_drill.check_{name}()"))
            await db.execute(text("DROP FUNCTION t12_drill.lock_cutover()"))
            await db.execute(text("DROP TABLE t12_drill.cutover_guard"))


async def freeze(db, tenant):
    """Fail immediately if any admitted writer has not committed yet."""
    await _check_target(db)
    guard = await db.scalar(
        text("SELECT tenant_id FROM t12_drill.cutover_guard WHERE tenant_id=:tenant AND NOT frozen FOR UPDATE NOWAIT"),
        {"tenant": tenant},
    )
    if guard is None:
        raise RuntimeError("guard unavailable or already frozen")
    await db.execute(
        text("UPDATE t12_drill.cutover_guard SET frozen=true, epoch=clock_timestamp() WHERE tenant_id=:tenant"),
        {"tenant": tenant},
    )


async def reconcile(db, tenant):
    """Allow only this transaction through. The committed guard remains closed."""
    await _check_target(db)
    result = await db.scalar(
        text(
            "UPDATE t12_drill.cutover_guard SET operator_xid=pg_current_xact_id() "
            "WHERE tenant_id=:tenant AND frozen RETURNING tenant_id"
        ),
        {"tenant": tenant},
    )
    if result is None:
        raise RuntimeError("freeze required")
