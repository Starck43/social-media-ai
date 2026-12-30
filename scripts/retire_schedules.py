"""Offline T101 contraction. Inspect a restored snapshot first, then pin it for apply.

Run from 0188 or the social source rename with all producers stopped. An inspection
executes the entire transaction and rolls it back. Applying requires the
matching snapshot from a separately restored, socket-only database.
No provider, scheduler or worker is started here.
"""

import argparse
import asyncio
import hashlib
import json
import re

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app.core.config import settings
from app.core.database import _check_startup_schema, async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass
from scripts.migrations.schedule_retirement import (
    _drop_locked_storage,
    _lock_catalog,
    _lock_defaults,
    _platform_access,
    _require_disposition,
)


def _upgrade(connection):
    cfg = Config("alembic.ini")
    cfg.attributes["connection"] = connection
    command.upgrade(cfg, "0189")


async def _snapshot(db, tables):
    """Compare rows in a stable order without returning any user data."""
    result = {}
    for name in tables:
        if not re.fullmatch("[a-z_][a-z0-9_]*", name):
            raise RuntimeError("Unexpected relation name")
        result[name] = tuple(
            (
                await db.execute(
                    text(
                        f"""
            SELECT count(*), sha256(convert_to(coalesce(string_agg(digest, '' ORDER BY digest), ''), 'UTF8'))
              FROM (SELECT encode(sha256(convert_to(row_to_json(t)::text,'UTF8')), 'hex') AS digest
                      FROM {settings.DB_SCHEMA}."{name}" t) AS receipts
        """
                    )
                )
            ).one()
        )
    return result


async def _exclusive(db):
    await db.execute(text("SELECT pg_stat_clear_snapshot()"))
    if await db.scalar(
        text(
            """
        SELECT EXISTS (SELECT FROM pg_stat_activity
           WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend')
    """
        )
    ):
        raise RuntimeError("Stop other database clients first")


async def retire(database: str, *, apply: str | None = None):
    schema = settings.DB_SCHEMA
    if schema not in {"test_schema", "public"} or current_tenant_id() is not None or is_bypass():
        raise ValueError("Expected the offline public schema with no workspace scope")
    async with async_session_maker() as db, db.begin():
        name, private, local = (
            await db.execute(
                text(
                    """
            SELECT current_database(), inet_server_addr() IS NULL AND current_setting('listen_addresses')='',
                   inet_server_addr() IN ('127.0.0.1','::1') AND inet_server_port()=5432
        """
                )
            )
        ).one()
        clone = private and re.fullmatch("t101clone[0-9]+", name)
        if database != name or not (clone or (local and schema == "public" and name == "social_manager" and apply)):
            raise ValueError("Expected a named offline clone or an explicitly pinned local apply")
        await _exclusive(db)
        await db.execute(text("SET LOCAL lock_timeout='2s'"))
        await db.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        await db.execute(text("SET LOCAL DateStyle='ISO, MDY'"))
        tables = (
            await db.scalars(
                text(
                    f"""
            SELECT relname FROM pg_class WHERE relnamespace='{schema}'::regnamespace
            AND relkind IN ('r','p') ORDER BY relname
        """
                )
            )
        ).all()
        if not tables or not all(re.fullmatch("[a-z_][a-z0-9_]*", name) for name in tables):
            raise RuntimeError("Unexpected schema inventory")
        relations = ", ".join(f'{schema}."{name}"' for name in tables)
        await db.execute(text(f"LOCK TABLE {relations} IN ACCESS EXCLUSIVE MODE NOWAIT"))
        revision = (await db.execute(text(f"SELECT version_num FROM {schema}.alembic_version"))).scalar_one()
        if revision not in {"0188", "0189"}:
            raise RuntimeError("Expected the reviewed schedule revision")
        original = await _snapshot(db, tables)
        proof = hashlib.sha256(repr(original).encode()).hexdigest()
        if apply is not None and apply != proof:
            raise RuntimeError("Snapshot has changed")
        point = await db.begin_nested()
        if revision == "0188":
            await (await db.connection()).run_sync(_upgrade)
            tables = ["social_sources" if name == "sources" else name for name in tables]
        await _check_startup_schema(await db.connection())
        if await db.scalar(text("SELECT to_regnamespace('t101_hold') IS NOT NULL")):
            raise RuntimeError("Parked schedule storage")
        count = await db.scalar(text(f"SELECT count(*) FROM {schema}.agent_tasks"))
        if count:
            await _lock_defaults(db)
            owners, credentials = await _platform_access(db)
            if not any(owner[3] for owner in owners) or not credentials:
                raise RuntimeError("Missing platform access")
        else:
            await _lock_catalog(db, 0, 0)
            await _require_disposition(db)
        before = await _snapshot(db, tables)
        for table, state in original.items():
            if (
                table not in {"model_types", "alembic_version"}
                and before["social_sources" if table == "sources" else table] != state
            ):
                raise RuntimeError("Source migration changed retained data")
        del before["agent_tasks"], before["agent_task_sources"]
        await _drop_locked_storage(db)
        await _check_startup_schema(await db.connection())
        if await _snapshot(db, before) != before:
            raise RuntimeError("Retained data changed")
        await _exclusive(db)
        if apply is None:
            await point.rollback()
            if await _snapshot(db, original) != original:
                raise RuntimeError("Reversal changed retained data")
        else:
            await point.commit()
        return {
            "outcome": "applied" if apply else "rolled_back",
            "snapshot": proof,
            "retained": len(before),
            "retired": count,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--database", required=True)
    parser.add_argument("--apply", metavar="RESTORED_SNAPSHOT")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(retire(args.database, apply=args.apply))))
