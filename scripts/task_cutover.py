"""Offline PostgreSQL maintenance for one workspace. Never installed on application startup."""

import argparse
import asyncio
import re

from sqlalchemy import text

from app.core.config import settings
from app.core.database import async_session_maker


def _schema():
    schema = settings.DB_SCHEMA
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", schema):
        raise ValueError("invalid schema")
    return f'"{schema}"'


# Direct foreign keys from unscoped tables into workspace-owned rows.
# Each tuple gives the local column, parent table and referenced column.
_INDIRECT = {
    "agent_task_sources": (("agent_task_id", "agent_tasks", "id"), ("source_id", "social_sources", "id")),
    "notification_receipts": (("notification_id", "notifications", "id"),),
    "workspace_connection_secrets": (("connection_id", "workspace_connections", "id"),),
    "llm_dispatch_reservation_events": (("dispatch_id", "llm_dispatch_receipts", "dispatch_id"),),
    "llm_dispatch_reservation_states": (("dispatch_id", "llm_dispatch_receipts", "dispatch_id"),),
    "personal_llm_billing_incidents": (("event_id", "llm_outcome_events", "event_id"),),
    "personal_llm_ledger_entries": (("event_id", "llm_outcome_events", "event_id"),),
    "personal_llm_reservation_states": (("latest_event_id", "llm_outcome_events", "event_id"),),
    "personal_llm_reservations": (("dispatch_id", "personal_llm_dispatches", "dispatch_id"),),
}


async def _tables(db):
    tables = set(
        await db.scalars(
            text(
                """
        SELECT table_name FROM information_schema.columns
        WHERE table_schema=:schema AND column_name='tenant_id' AND table_name <> 'cutover_guard'
    """
            ),
            {"schema": settings.DB_SCHEMA},
        )
    )
    if not {"agent_tasks", "jobs", "tasks", "task_bindings", "task_runs", "planner_tasks"} <= tables:
        raise RuntimeError("incomplete workspace schema")
    tables.update(_INDIRECT)
    tables.add("tenants")
    return tables


async def _verify_guards(db):
    expected = {(table, f"t12_{event}") for table in await _tables(db) for event in ("insert", "update", "delete")}
    actual = await db.execute(
        text(
            """
        SELECT c.relname, t.tgname FROM pg_trigger t
        JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=:schema AND t.tgenabled IN ('O','A')
    """
        ),
        {"schema": settings.DB_SCHEMA},
    )
    if not expected.issubset(set(actual)):
        raise RuntimeError("guard inventory changed")


async def install(db, tenant):
    s = _schema()
    if type(tenant) is not int or tenant <= 0:
        raise ValueError("invalid tenant")
    await db.execute(text("SET LOCAL lock_timeout = '2s'"))
    await db.execute(
        text(
            f"""
        CREATE TABLE {s}.cutover_guard (
            tenant_id integer PRIMARY KEY REFERENCES {s}.tenants(id),
            frozen boolean NOT NULL DEFAULT false,
            pilot boolean NOT NULL DEFAULT false,
            operator_xid xid8,
            frozen_xid xid8,
            epoch timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """
        )
    )
    await db.execute(text(f"INSERT INTO {s}.cutover_guard(tenant_id) VALUES (:tenant)"), {"tenant": tenant})
    # One current post-image, stored as ciphertext. No plaintext or historical bodies.
    await db.execute(
        text(
            f"""
        CREATE TABLE {s}.cutover_checkpoint (
            task_id integer PRIMARY KEY,
            initial_version integer NOT NULL,
            version integer NOT NULL,
            title_encrypted text NOT NULL,
            description_encrypted text,
            digest bytea NOT NULL
        )
    """
        )
    )
    for name in ("cutover_guard", "cutover_checkpoint"):
        await db.execute(text(f"REVOKE ALL ON {s}.{name} FROM PUBLIC"))
    await db.execute(
        text(
            f"""
        CREATE FUNCTION {s}.cutover_hash(t {s}.tasks) RETURNS bytea
        LANGUAGE sql STABLE SET search_path = pg_catalog SET timezone = 'UTC' AS $$
            SELECT sha256(convert_to((to_jsonb(t) - 'pii_updated_at')::text, 'UTF8'))
        $$
    """
        )
    )
    await db.execute(
        text(
            f"""
        CREATE FUNCTION {s}.lock_cutover() RETURNS boolean LANGUAGE plpgsql
        SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            guard {s}.cutover_guard%ROWTYPE;
        BEGIN
            SELECT * INTO STRICT guard FROM {s}.cutover_guard WHERE tenant_id={tenant} FOR SHARE NOWAIT;
            IF guard.operator_xid = pg_current_xact_id() THEN RETURN false; END IF;
            IF guard.frozen OR transaction_timestamp() <= guard.epoch THEN
                RAISE EXCEPTION 'workspace fenced' USING ERRCODE = '55P03';
            END IF;
            RETURN guard.pilot;
        END $$
    """
        )
    )
    await db.execute(
        text(
            f"""
        CREATE FUNCTION {s}.check_cutover() RETURNS trigger LANGUAGE plpgsql
        SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
            IF NOT {s}.lock_cutover() THEN RETURN NULL; END IF;
            IF TG_TABLE_NAME = 'tasks' AND TG_OP = 'UPDATE' THEN
                IF NEW.recurrence_source = 'planner' AND NEW.deleted_at IS NULL
                    AND NEW.version = OLD.version + 1
                    AND (to_jsonb(NEW) - ARRAY['title_encrypted','description_encrypted','version','updated_at','pii_updated_at'])
                      = (to_jsonb(OLD) - ARRAY['title_encrypted','description_encrypted','version','updated_at','pii_updated_at'])
                    AND NOT EXISTS (SELECT FROM {s}.legacy_task_ids WHERE tenant_id={tenant} AND task_id=OLD.id)
                THEN
                    UPDATE {s}.cutover_checkpoint SET version=NEW.version,
                        title_encrypted=NEW.title_encrypted, description_encrypted=NEW.description_encrypted,
                        digest={s}.cutover_hash(NEW)
                    WHERE task_id=OLD.id AND version=OLD.version AND digest={s}.cutover_hash(OLD);
                    IF FOUND THEN RETURN NULL; END IF;
                END IF;
            END IF;
            RAISE EXCEPTION 'workspace fenced' USING ERRCODE = '55P03';
        END $$
    """
        )
    )
    # AFTER checks see final row images, including changes by BEFORE triggers.
    tables = await _tables(db)
    for table in sorted(tables):
        if not table.isidentifier() or not table.isascii():
            raise ValueError("unexpected relation")
        column = "id" if table == "tenants" else "tenant_id"
        function = "check_cutover"
        if table in _INDIRECT:
            affected = " OR ".join(
                f"EXISTS (SELECT FROM {s}.{parent} " f"WHERE {key} IN (OLD.{fk}, NEW.{fk}) AND tenant_id = {tenant})"
                for fk, parent, key in _INDIRECT[table]
            )
            function = f"check_{table}"
            # PostgreSQL WHEN clauses cannot contain a subquery.
            await db.execute(
                text(
                    f"""
                CREATE FUNCTION {s}.{function}() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
                BEGIN
                    IF {affected} THEN
                        IF {s}.lock_cutover() THEN
                            RAISE EXCEPTION 'workspace fenced' USING ERRCODE = '55P03';
                        END IF;
                    END IF;
                    RETURN NULL;
                END $$
            """
                )
            )
        for event, condition in (
            ("INSERT", f"NEW.{column} = {tenant}"),
            ("DELETE", f"OLD.{column} = {tenant}"),
            ("UPDATE", f"OLD.{column} = {tenant} OR NEW.{column} = {tenant}"),
        ):
            when = "" if table in _INDIRECT else f"WHEN ({condition})"
            await db.execute(
                text(
                    f"""
                CREATE TRIGGER t12_{event} AFTER {event} ON {s}."{table}"
                FOR EACH ROW {when} EXECUTE FUNCTION {s}.{function}()
            """
                )
            )
    for function in ("lock_cutover", "check_cutover", *(f"check_{table}" for table in _INDIRECT)):
        await db.execute(text(f"REVOKE EXECUTE ON FUNCTION {s}.{function}() FROM PUBLIC"))
    return tables


async def freeze(db, tenant):
    """Fail immediately if any admitted writer has not committed yet."""
    s = _schema()
    guard = await db.scalar(
        text(f"SELECT tenant_id FROM {s}.cutover_guard WHERE tenant_id=:tenant AND NOT frozen FOR UPDATE NOWAIT"),
        {"tenant": tenant},
    )
    if guard is None:
        raise RuntimeError("guard unavailable or already frozen")
    await _verify_guards(db)
    await db.execute(
        text(
            f"UPDATE {s}.cutover_guard SET frozen=true, frozen_xid=pg_current_xact_id(), epoch=clock_timestamp() WHERE tenant_id=:tenant"
        ),
        {"tenant": tenant},
    )


async def transition(db, tenant, action):
    """Require a separately committed freeze before each maintenance transition."""
    s = _schema()
    params = {"tenant": tenant}
    pilot = await db.scalar(
        text(
            f"""
        SELECT pilot FROM {s}.cutover_guard WHERE tenant_id=:tenant AND frozen
        AND frozen_xid <> pg_current_xact_id()
        FOR UPDATE NOWAIT
    """
        ),
        params,
    )
    if pilot is None:
        raise RuntimeError("committed freeze required")
    await _verify_guards(db)
    if action not in ("pilot", "rollback", "repair", "resume"):
        raise ValueError("invalid action")
    if action != "rollback" and await db.scalar(
        text(
            f"""
        SELECT EXISTS (SELECT FROM {s}.jobs WHERE tenant_id=:tenant AND status NOT IN ('done','failed','cancelled'))
            OR EXISTS (SELECT FROM {s}.task_runs WHERE tenant_id=:tenant
                       AND status NOT IN ('done','failed','cancelled','skipped'))
    """
        ),
        params,
    ):
        raise RuntimeError("drain jobs and task runs")
    if action == "pilot":
        if pilot:
            raise RuntimeError("already in pilot")
        await db.execute(
            text(
                f"""
            INSERT INTO {s}.cutover_checkpoint
            SELECT id, version, version, title_encrypted, description_encrypted, {s}.cutover_hash(t)
            FROM {s}.tasks t WHERE tenant_id=:tenant
        """
            ),
            params,
        )
    elif action == "rollback":
        if await db.scalar(
            text(f"SELECT EXISTS (SELECT FROM {s}.cutover_checkpoint WHERE initial_version <> version)")
        ):
            raise RuntimeError("committed Tasks changes require forward recovery")
    elif not pilot:
        raise RuntimeError("pilot required")

    if action == "repair":
        # Only the two encrypted fields admitted during the pilot can be restored.
        # The independent post-image digest must still match after the repair.
        await db.execute(
            text(f"UPDATE {s}.cutover_guard SET operator_xid=pg_current_xact_id() WHERE tenant_id=:tenant"), params
        )
        await db.execute(
            text(
                f"""
            UPDATE {s}.tasks t SET title_encrypted=c.title_encrypted, description_encrypted=c.description_encrypted
            FROM {s}.cutover_checkpoint c WHERE t.tenant_id=:tenant AND t.id=c.task_id AND t.version=c.version
            AND (t.title_encrypted,t.description_encrypted) IS DISTINCT FROM (c.title_encrypted,c.description_encrypted)
        """
            ),
            params,
        )
    if pilot or action == "pilot":
        if await db.scalar(
            text(
                f"""
            SELECT EXISTS (
                SELECT FROM (SELECT id,version,title_encrypted,description_encrypted,{s}.cutover_hash(t) AS digest FROM {s}.tasks t
                    WHERE tenant_id=:tenant) t FULL JOIN {s}.cutover_checkpoint c ON c.task_id=t.id
                WHERE (t.version,t.digest,t.title_encrypted,t.description_encrypted)
                    IS DISTINCT FROM (c.version,c.digest,c.title_encrypted,c.description_encrypted)
            )
        """
            ),
            params,
        ):
            raise RuntimeError("checkpoint mismatch")
    if action == "rollback":
        await db.execute(text(f"DELETE FROM {s}.cutover_checkpoint"))
    await db.execute(
        text(
            f"""
        UPDATE {s}.cutover_guard SET frozen=:frozen, pilot=:pilot, operator_xid=NULL, epoch=clock_timestamp()
        WHERE tenant_id=:tenant
    """
        ),
        {**params, "frozen": action == "repair", "pilot": action != "rollback"},
    )


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "freeze", "pilot", "repair", "resume", "rollback", "status"))
    parser.add_argument("--database", required=True)
    parser.add_argument("--schema", required=True)
    parser.add_argument("--tenant-id", type=int, required=True)
    args = parser.parse_args()
    tenant = args.tenant_id
    async with async_session_maker() as db, db.begin():
        if settings.DB_SCHEMA != args.schema or await db.scalar(text("SELECT current_database()")) != args.database:
            raise RuntimeError("unexpected database or schema")
        await db.execute(text("SET LOCAL lock_timeout='2s'"))
        if args.action == "install":
            await install(db, tenant)
        elif args.action == "freeze":
            await freeze(db, tenant)
        elif args.action != "status":
            await transition(db, tenant, args.action)
        s = _schema()
        result = (
            (
                await db.execute(
                    text(
                        f"""
            SELECT tenant_id,frozen,pilot,epoch,
                (SELECT count(*) FROM {s}.cutover_checkpoint WHERE version<>initial_version) AS edited
            FROM {s}.cutover_guard WHERE tenant_id=:tenant
        """
                    ),
                    {"tenant": tenant},
                )
            )
            .mappings()
            .one()
        )
    print(dict(result))


if __name__ == "__main__":
    asyncio.run(main())
