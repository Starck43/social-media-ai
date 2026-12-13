"""Disposable wrapper around the offline operator guard."""

from contextlib import asynccontextmanager

from sqlalchemy import text

from app.core.config import settings
from app.core.database import async_session_maker
from scripts.task_cutover import _INDIRECT, freeze, install

__all__ = ["freeze", "reconcile", "rehearsal_guard"]


async def _check_target(db):
    if settings.DB_SCHEMA != "t12_drill" or not await db.scalar(
        text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''")
    ):
        raise RuntimeError("private t12_drill socket required")


@asynccontextmanager
async def rehearsal_guard(tenant):
    """Attach the guard only to the disposable schema, then remove our exact objects."""
    async with async_session_maker() as db, db.begin():
        await _check_target(db)
        tables = await install(db, tenant)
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
            await db.execute(text("DROP FUNCTION t12_drill.cutover_hash(t12_drill.tasks)"))
            await db.execute(text("DROP TABLE t12_drill.cutover_checkpoint"))
            await db.execute(text("DROP TABLE t12_drill.cutover_guard"))


async def reconcile(db, tenant):
    """Allow only this transaction through. The committed guard remains closed."""
    await _check_target(db)
    s = "t12_drill"
    result = await db.scalar(
        text(
            f"UPDATE {s}.cutover_guard SET operator_xid=pg_current_xact_id() "
            "WHERE tenant_id=:tenant AND frozen AND NOT pilot RETURNING tenant_id"
        ),
        {"tenant": tenant},
    )
    if result is None:
        raise RuntimeError("freeze required")
