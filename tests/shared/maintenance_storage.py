"""Reversibly park only reviewed synthetic schedules on the T85 private cluster."""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy import text

from app.core.database import async_session_maker
from app.tasks.maintenance import check_guards
from scripts.rehearse_task_fence import _check_target
from scripts.transfer_system_schedule import inspect_schedule


@asynccontextmanager
async def without_schedules(*, alias: tuple[int, int] | None = None, seal: bool = False, sources: bool = False):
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
            if sources:
                await db.execute(text("ALTER TABLE t12_drill.agent_task_sources DROP CONSTRAINT t101_no_links"))
                await db.execute(text("ALTER TABLE t12_drill.sources DROP CONSTRAINT t101_no_owner"))
            if seal:
                await db.execute(text("ALTER TABLE t12_drill.jobs DROP CONSTRAINT t101_jobs_without_schedules"))
            await db.execute(text("DROP SCHEMA t101_hold"))
            await check_guards(db)
