"""Prove one canonical path with legacy relations out of reach, then reverse."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.dispatcher import _execute_claimed
from app.models.managers.job_manager import JobManager
from app.services import task_run_operations
from app.services.task_run_admission import task_run_service
from app.tasks.maintenance import check_guards
from scripts.rehearse_task_fence import _check_target
from tests.jobs.test_p22_t04_run_admission_db import _publish

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@asynccontextmanager
async def _without_schedules():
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
        if await db.scalar(text("SELECT EXISTS (SELECT FROM t12_drill.agent_tasks)")):
            raise RuntimeError("Expected an empty disposable legacy store")
        await db.execute(text("ALTER TABLE t12_drill.agent_task_sources SET SCHEMA t101_hold"))
        await db.execute(text("ALTER TABLE t12_drill.agent_tasks SET SCHEMA t101_hold"))
    try:
        async with async_session_maker() as db:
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
            await db.execute(text("DROP SCHEMA t101_hold"))
            await check_guards(db)


async def test_native_run_and_replay_across_storage_reversal(workspace, monkeypatch):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires the disposable socket-only T85 cluster")
    provider = MagicMock(return_value=[(42, 1, "a@example.invalid", "", "S", None, None, None)])
    monkeypatch.setattr(task_run_operations, "_read_folder", provider)
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")
    async with _without_schedules():
        task, reference, _ = await _publish(workspace)

        async def admit():
            return await task_run_service.admit_manual(
                task.id, expected_revision=reference.revision, request_key="t101-native"
            )

        with workspace.scope():
            first, other = await asyncio.gather(admit(), admit())
        assert first.replayed != other.replayed
        assert (first.run_id, first.job_id) == (other.run_id, other.job_id)
        job = await JobManager.claim_job(first.job_id)
        assert job is not None and job.agent_task_id is None
        assert (await _execute_claimed(job))["status"] == "done"
        with workspace.scope():
            before = await task_run_service.get_receipt(first.run_id)
        assert before.status == "done" and before.result["coverage"] == "complete"
    with workspace.scope():
        replay = await admit()
        assert replay.replayed and (replay.run_id, replay.job_id) == (first.run_id, first.job_id)
        assert await task_run_service.get_receipt(first.run_id) == before
    provider.assert_called_once()
