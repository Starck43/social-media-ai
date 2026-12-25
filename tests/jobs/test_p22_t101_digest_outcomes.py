"""Claim-bound checkpoint settlement on disposable PostgreSQL with fake transport."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.dispatcher import JobOutcomePersistenceError, execute_job
from app.models import DigestRun, Job
from app.models.managers.job_manager import JobManager
from app.models.planner import LegacyTaskId
from app.services.digest.delivery_outcomes import DeliveryFailure
from app.services.digest.job_delivery import finalize_digest_job
from app.services.planner.legacy_migration import AGENT_NAMESPACE, _agent_fingerprint
from scripts.migrations.schedule_commands import ScheduleCommands
from scripts.rehearse_task_fence import _check_target
from tests.jobs.test_digest_job_delivery import claim, execute
from tests.jobs.test_digest_job_delivery import fake_build as fake_build
from tests.jobs.test_digest_job_delivery import requeue, target, transport
from tests.shared.legacy_schedules import AgentTask, schedule_rows
from tests.shared.legacy_task_creation import seed_legacy_mirror

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _trial(workspace):
    async with async_session_maker() as db, db.begin():
        row = AgentTask(
            tenant_id=workspace.tenants[0].id,
            name="Checkpoint trial",
            job_type="digest",
            cron_expr="0 9 * * *",
            next_run_at=datetime.now(timezone.utc),
            payload={"deactivate_after_success": True},
        )
        db.add(row)
        await db.flush()
        await seed_legacy_mirror(db, row, owner_user_id=workspace.user.id)
        return row.id


async def test_no_detached_schedule_outcome_writer():
    assert not hasattr(JobManager, "_record_task_result")
    assert not hasattr(ScheduleCommands, "record_result")
    assert AgentTask.objects is None


async def test_checkpoint_terminal_trial_and_mirror_share_job_completion(workspace, fake_build, monkeypatch):
    await target(workspace.tenants[0])
    channel = transport(monkeypatch, AsyncMock(return_value={"outcome": "sent", "message_id": "receipt"}))
    with workspace.scope():
        task_id = await _trial(workspace)
        job = await claim(task_id=task_id)
        result = await execute(job)
        assert await finalize_digest_job(job, result=result) is False
        assert await finalize_digest_job(job, failure=DeliveryFailure("late")) is None
        async with async_session_maker() as db:
            stored = await db.get(Job, job.id)
            task = await db.get(AgentTask, task_id)
            link = await db.scalar(
                select(LegacyTaskId).filter_by(
                    tenant_id=stored.tenant_id, legacy_namespace=AGENT_NAMESPACE, legacy_id=task_id
                )
            )
            assert stored.status == "done" and stored.llm_cost is None
            assert task.last_status == "ok" and task.last_run_at == stored.finished_at
            assert not task.is_active and task.next_run_at is None
            assert link.source_fingerprint == _agent_fingerprint(task)
            assert link.details["is_active"] is False
            assert (await db.get(DigestRun, result["run_id"])).llm_cost == 0.12
    channel.send_part.assert_awaited_once()
    fake_build.summarize.assert_awaited_once()


async def test_checkpoint_retry_and_stale_claim_do_not_write_terminal_summary(workspace):
    with workspace.scope():
        task_id = await _trial(workspace)
        first = await claim(task_id=task_id)
        assert await finalize_digest_job(first, failure=DeliveryFailure("busy", retryable=True)) is True
        assert (await schedule_rows.get(id=task_id)).last_status is None
        current = await requeue(first)
        assert await finalize_digest_job(first, failure=DeliveryFailure("stale")) is None
        assert (await schedule_rows.get(id=task_id)).last_status is None
        assert await finalize_digest_job(current, failure=DeliveryFailure("blocked")) is False
        task = await schedule_rows.get(id=task_id)
        stored = await Job.objects.get(id=current.id)
        assert stored.status == task.last_status == "failed"
        assert task.last_run_at == stored.finished_at and task.last_error == "blocked"
        assert task.is_active and task.next_run_at is not None


async def test_checkpoint_projection_fault_never_reclassifies_a_sent_part(workspace, fake_build, monkeypatch):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires disposable socket PostgreSQL")
    await target(workspace.tenants[0])
    channel = transport(monkeypatch, AsyncMock(return_value={"outcome": "sent", "message_id": "receipt"}))
    with workspace.scope():
        task_id = await _trial(workspace)
        job = await claim(task_id=task_id)
        async with async_session_maker() as db, db.begin():
            await _check_target(db)
            await db.execute(
                text(
                    "ALTER TABLE t12_drill.agent_tasks ADD CONSTRAINT cx_reject_success "
                    "CHECK (last_status IS DISTINCT FROM 'ok') NOT VALID"
                )
            )
        try:
            with pytest.raises(JobOutcomePersistenceError):
                await execute_job(job, AsyncMock(side_effect=AssertionError("legacy fallback")))
        finally:
            async with async_session_maker() as db, db.begin():
                await _check_target(db)
                await db.execute(text("ALTER TABLE t12_drill.agent_tasks DROP CONSTRAINT cx_reject_success"))
        stored = await Job.objects.get(id=job.id)
        task = await schedule_rows.get(id=task_id)
        assert stored.status == "running" and stored.finished_at is None and stored.error is None
        assert task.is_active and task.last_status is None
        assert stored.result["status"] == "sent" and stored.llm_cost is None
        run = await DigestRun.objects.get(id=stored.result["run_id"])
        assert run.status == "sent" and run.llm_cost == 0.12
        assert run.delivery_state["targets"][0]["parts"][0]["status"] == "sent"
        # Settle the same owned claim from its receipt, without rebuilding or sending.
        assert await finalize_digest_job(job, result=stored.result) is False
        assert (await Job.objects.get(id=job.id)).status == "done"
        assert not (await schedule_rows.get(id=task_id)).is_active
    fake_build.summarize.assert_awaited_once()
    channel.send_part.assert_awaited_once()


@pytest.mark.parametrize("field", ["tenant_id", "job_type", "initiated_by_user_id", "task_run_id"])
async def test_changed_checkpoint_identity_cannot_settle(workspace, field):
    with workspace.scope():
        task_id = await _trial(workspace)
        job = await claim(task_id=task_id)
        values = {
            "tenant_id": workspace.tenants[1].id,
            "job_type": "collect",
            "initiated_by_user_id": workspace.user.id,
            "task_run_id": 1,
        }
        setattr(job, field, values[field])
        assert await finalize_digest_job(job, failure=DeliveryFailure("stale")) is None
        assert (await Job.objects.get(id=job.id)).status == "running"
        assert (await schedule_rows.get(id=task_id)).last_run_at is None
