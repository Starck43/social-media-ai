"""Prove one canonical path with legacy relations out of reach, then reverse."""

import asyncio
from unittest.mock import MagicMock

import pytest

from app.core.config import settings
from app.jobs.dispatcher import _execute_claimed
from app.models.managers.job_manager import JobManager
from app.services import task_run_operations
from app.services.task_launch import launch_published_task
from app.services.task_run_admission import task_run_service
from tests.jobs.test_p22_t04_run_admission_db import _publish
from tests.shared.maintenance_storage import without_schedules

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_native_run_and_replay_across_storage_reversal(workspace, monkeypatch):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires the disposable socket-only T85 cluster")
    provider = MagicMock(return_value=[(42, 1, "a@example.invalid", "", "S", None, None, None)])
    monkeypatch.setattr(task_run_operations, "_read_folder", provider)
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")
    async with without_schedules():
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
    with workspace.scope():
        replay = await admit()
        assert replay.replayed and (replay.run_id, replay.job_id) == (first.run_id, first.job_id)
        assert await task_run_service.get_receipt(first.run_id) == before
    provider.assert_called_once()
