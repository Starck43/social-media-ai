"""Prove one canonical path with legacy relations out of reach, then reverse."""

import asyncio
from unittest.mock import MagicMock

import pytest

from app.core.config import settings
from app.core.database import async_engine
from app.jobs.dispatcher import _execute_claimed
from app.models.managers.job_manager import JobManager
from app.services import task_run_operations
from app.services.task_launch import launch_published_task
from app.services.task_run_admission import task_run_service
from tests.jobs.test_p22_t04_run_admission_db import _publish
from tests.shared.maintenance_storage import without_schedules

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize("sealed", [False, True], ids=["parked", "sealed"])
async def test_native_run_and_replay_across_storage_reversal(workspace, monkeypatch, sealed):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires the disposable socket-only T85 cluster")
    provider = MagicMock(return_value=[(42, 1, "a@example.invalid", "", "S", None, None, None)])
    monkeypatch.setattr(task_run_operations, "_read_folder", provider)
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")
    async with without_schedules(seal=sealed, sources=sealed, scenarios=sealed, launches=sealed):
        task, reference, _ = await _publish(workspace)

        async def admit():
            return await launch_published_task(task.id, expected_revision=reference.revision, request_key="t101-native")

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

        async def verify_replay():
            # A fresh worker cannot rely on the original connection or claim.
            await async_engine.dispose()
            with workspace.scope():
                replay = await admit()
                assert replay.replayed and (replay.run_id, replay.job_id) == (first.run_id, first.job_id)
                assert await task_run_service.get_receipt(first.run_id) == before
            assert await JobManager.claim_job(first.job_id) is None

        await verify_replay()
    await verify_replay()
    provider.assert_called_once()


@pytest.mark.parametrize(
    "statements",
    [
        ["CREATE VIEW t12_drill.unreviewed AS SELECT id FROM t12_drill.agent_tasks"],
        ["CREATE TABLE t12_drill.unreviewed (ref integer REFERENCES t12_drill.agent_tasks(id))"],
        ["CREATE TABLE t12_drill.unreviewed (ref t12_drill.agent_task_sources)"],
        [
            "ALTER TABLE t12_drill.jobs DROP CONSTRAINT fk_jobs_agent_task",
            "ALTER TABLE t12_drill.jobs ADD CONSTRAINT fk_jobs_agent_task FOREIGN KEY (agent_task_id) "
            "REFERENCES t12_drill.agent_tasks(id) ON DELETE CASCADE",
        ],
        ["ALTER TABLE t12_drill.agent_task_sources DISABLE TRIGGER guard_task_source_binding"],
        [
            "CREATE FUNCTION t12_drill.unreviewed() RETURNS bigint LANGUAGE SQL AS "
            "'SELECT count(*) FROM t12_drill.agent_task_sources'"
        ],
    ],
    ids=["view", "foreign-key", "row-type", "changed-cascade", "disabled-trigger", "routine"],
)
async def test_catalog_drift_stops_before_contraction(workspace, statements):
    from sqlalchemy import text

    from app.core.database import async_session_maker
    from scripts.inspect_legacy_tasks import storage_dependencies, storage_review
    from scripts.rehearse_task_fence import _check_target
    from tests.shared.maintenance_storage import contract_schedules

    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires the disposable socket-only T85 cluster")
    async with async_session_maker() as db:
        await _check_target(db)
        before = await storage_review()
        assert before == {
            "stores": 2,
            "foreign_keys": 6,
            "triggers": 4,
            "routine_leads": 4,
            "other_normal_dependencies": 0,
            "catalog_matches": True,
        }
        point = await db.begin_nested()
        for statement in statements:
            await db.execute(text(statement))
        drift = await storage_dependencies(db)
        assert not drift["catalog_matches"]
        assert "unreviewed" not in str(drift)
        with pytest.raises(RuntimeError, match="Schedule storage dependencies changed"):
            await contract_schedules(db)
        assert not await db.scalar(text("""
            SELECT EXISTS (SELECT FROM pg_constraint WHERE conrelid = 't12_drill.jobs'::regclass
                AND conname = 't101_jobs_without_schedules')
        """))
        assert await storage_dependencies(db) == drift
        await point.rollback()
        assert await storage_dependencies(db) == before
