"""Real PostgreSQL: grouped results and atomic, scoped waiting-run replacement."""

import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.models import Job
from app.models.planner import TaskRun
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from app.services.workspace.task_run_window import grouped_run_window
from tests.jobs.test_p22_t04_run_admission_db import _publish

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_group_before_limit_and_prefer_pending_over_later_skips(workspace):
    with workspace.scope():
        task, ref, _ = await _publish(workspace)
        first = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="first")
        for number in range(8):
            await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key=f"skip-{number}")
        for number in range(6):
            other, other_ref, _ = await _publish(workspace)
            await task_run_service.admit_manual(
                other.id, expected_revision=other_ref.revision, request_key=f"other-{number}"
            )
        page = await grouped_run_window(limit=10)
        assert len(page["items"]) == 7
        card = next(item for item in page["items"] if item["task_id"] == task.id)
        assert card["attempts"] == 9 and card["run_id"] == first.run_id
        assert card["outcome"] == "pending" and "обработчик" in card["waiting_reason"]
        assert isinstance(card["at"], datetime)
        assert len((await grouped_run_window(limit=6))["items"]) == 6
    with workspace.scope(1):
        assert (await grouped_run_window())["items"] == []


async def test_retry_cancels_pending_job_and_run_and_replays_same_intent(workspace):
    task, ref, _ = await _publish(workspace)
    with workspace.scope():
        first = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="first")
        replacement = await task_run_service.admit_manual(
            task.id, expected_revision=ref.revision, request_key="replace", replace_run_id=first.run_id
        )
        replay = await task_run_service.admit_manual(
            task.id, expected_revision=ref.revision, request_key="replace", replace_run_id=first.run_id
        )
        assert replay.replayed and replay.run_id == replacement.run_id
        assert replacement.status == "pending" and replacement.run_id != first.run_id
        assert (await task_run_service.get_receipt(first.run_id)).status == "cancelled"
        with pytest.raises(TaskRunAdmissionError, match="retry_unavailable"):
            await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key="stale-form", replace_run_id=first.run_id
            )
        assert (await task_run_service.get_receipt(replacement.run_id)).status == "pending"
    async with async_session_maker() as session:
        job = await session.get(Job, first.job_id)
        assert job.status == "failed" and job.finished_at is not None
        old = await session.get(TaskRun, first.run_id)
        assert old.result["reason"] == "superseded"


@pytest.mark.parametrize("state", ["running", "unknown", "attempted", "checkpoint", "started_step"])
async def test_retry_refuses_started_or_ambiguous_work(workspace, state):
    task, ref, _ = await _publish(workspace)
    with workspace.scope():
        old = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="first")
    async with async_session_maker() as session, session.begin():
        run = await session.get(TaskRun, old.run_id)
        job = await session.get(Job, old.job_id)
        if state in {"running", "unknown"}:
            run.status = state
            job.status = "running" if state == "running" else "failed"
        elif state == "attempted":
            job.attempts = 1
            job.started_at = datetime.now(timezone.utc)
        elif state == "checkpoint":
            run.checkpoint_encrypted = "previous evidence"
        else:
            run.result = {"steps": {"analysis": {"status": "started"}}}
    with workspace.scope():
        with pytest.raises(TaskRunAdmissionError, match="retry_"):
            await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key="unsafe", replace_run_id=old.run_id
            )
    async with async_session_maker() as session:
        assert len(list(await session.scalars(select(TaskRun).where(TaskRun.task_id == task.id)))) == 1


async def test_locked_queue_claim_wins_without_deadlock_or_cancellation(workspace):
    task, ref, _ = await _publish(workspace)
    with workspace.scope():
        old = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="first")
        async with async_session_maker() as worker, worker.begin():
            await worker.get(Job, old.job_id, with_for_update=True)
            with pytest.raises(TaskRunAdmissionError, match="retry_unavailable"):
                await asyncio.wait_for(
                    task_run_service.admit_manual(
                        task.id, expected_revision=ref.revision, request_key="race", replace_run_id=old.run_id
                    ),
                    timeout=3,
                )
        assert (await task_run_service.get_receipt(old.run_id)).status == "pending"


async def test_wrong_revision_and_cross_tenant_retry_preserve_original(workspace):
    task, ref, _ = await _publish(workspace)
    with workspace.scope():
        old = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="first")
        with pytest.raises(ValueError):
            await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision + 1, request_key="wrong", replace_run_id=old.run_id
            )
        assert (await task_run_service.get_receipt(old.run_id)).status == "pending"
    with workspace.scope(1):
        with pytest.raises((ValueError, PermissionError)):
            await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key="foreign", replace_run_id=old.run_id
            )
