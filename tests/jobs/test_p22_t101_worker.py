"""Canonical scheduler, execution and outcome identity on either side of the T85 fence."""

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import JobClaim, JobClaimLostError, OutcomeAck
from app.jobs.dispatcher import _execute_claimed
from app.models import AgentTask, Job, TenantUser
from app.models.managers.job_manager import JobManager
from app.models.planner.task_run import TaskRun, TaskTrigger
from app.services import task_run_operations
from app.services.social.connector_authorizations import AuthorizationUnavailable
from app.services.social.telegram_grant_access import SourceGrantSelection
from app.services.social.telegram_runtime_access import _capture_execution, _check_execution
from app.services.task_run_admission import task_run_service
from app.services.task_run_triggers import task_trigger_service
from tests.jobs.test_p22_t04_run_admission_db import _publish
from tests.shared.maintenance_storage import without_schedules

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
def provider(monkeypatch):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires the disposable socket-only T85 cluster")
    reader = MagicMock(return_value=[(42, 1, "a@example.invalid", "", "S", None, None, None)])
    monkeypatch.setattr(task_run_operations, "_read_folder", reader)
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")
    return reader


async def _manual(workspace):
    task, revision, _ = await _publish(workspace)
    with workspace.scope():
        return await task_run_service.admit_manual(task.id, expected_revision=revision.revision, request_key="AG")


@pytest.mark.parametrize("change", ["missing", "before_claim", "after_claim", "mixed"])
async def test_worker_refuses_identity_drift_without_effect_or_requeue(workspace, provider, change):
    receipt = await _manual(workspace)
    if change != "after_claim":
        async with async_session_maker() as db, db.begin():
            job = await db.get(Job, receipt.job_id)
            if change == "mixed":
                legacy = AgentTask(tenant_id=job.tenant_id, name="AG", cron_expr="@once", job_type="collect")
                db.add(legacy)
                await db.flush()
                job.agent_task_id = legacy.id
            else:
                job.initiated_by_user_id = None if change == "missing" else workspace.other_user.id
    job = await JobManager.claim_job(receipt.job_id)
    if change == "after_claim":
        async with async_session_maker() as db, db.begin():
            (await db.get(Job, job.id)).initiated_by_user_id = workspace.other_user.id

    async def refuse():
        with pytest.raises(JobClaimLostError):
            try:
                await _execute_claimed(job)
            finally:
                provider.assert_not_called()
        async with async_session_maker() as db, db.begin():
            run = await db.get(TaskRun, receipt.run_id)
            assert run.status == "running" and run.result is None
            (await db.get(Job, job.id)).locked_at = datetime.now(timezone.utc) - timedelta(hours=2)
        with tenant_scope(job.tenant_id):
            assert await JobManager().reap_stale(timeout_minutes=30) == 1

    if change == "mixed":
        await refuse()
    else:
        async with without_schedules(seal=True):
            await refuse()
    async with async_session_maker() as db:
        run = await db.get(TaskRun, receipt.run_id)
        current = await db.get(Job, job.id)
        assert (current.status, current.attempts, run.status) == ("failed", 1, "unknown")
        assert run.principal_id == workspace.user.id and run.payer_user_id is None
    assert await JobManager.claim_job(job.id) is None


@pytest.mark.parametrize("change", ["job", "run", "rebind"])
async def test_finalizer_rechecks_the_admitted_pair(workspace, provider, change):
    receipt = await _manual(workspace)
    claim = JobClaim.capture(await JobManager.claim_job(receipt.job_id))
    async with without_schedules(seal=True):
        async with async_session_maker() as db, db.begin():
            job = await db.get(Job, claim.job_id)
            run = await db.get(TaskRun, receipt.run_id)
            if change == "job":
                job.initiated_by_user_id = workspace.other_user.id
            elif change == "run":
                run.principal_id = workspace.other_user.id
            else:
                # Replace both pointers with a different, otherwise consistent pair.
                run.job_id = None
                await db.flush()
                other = TaskRun(
                    tenant_id=run.tenant_id,
                    task_id=run.task_id,
                    revision=run.revision,
                    principal_id=run.principal_id,
                    manual_actor_id=run.manual_actor_id,
                    request_key="another",
                    fingerprint=run.fingerprint,
                    effective_at=run.effective_at,
                    admitted_inputs_encrypted=run.admitted_inputs_encrypted,
                    job_id=job.id,
                    status="running",
                )
                run.status = "unknown"
                await db.flush()
                db.add(other)
                await db.flush()
                job.task_run_id = other.id
        manager = JobManager()
        with tenant_scope(claim.tenant_id):
            retry = await manager.mark_failed(claim.job_id, "synthetic", allow_retry=True, claim=claim)
            assert retry.acknowledgement == OutcomeAck.CLAIM_LOST
            done = await manager.mark_done(claim.job_id, result={"synthetic": True}, claim=claim)
            assert done.acknowledgement == OutcomeAck.CLAIM_LOST
        async with async_session_maker() as db:
            job = await db.get(Job, claim.job_id)
            assert job.status == "running" and job.result is None and job.error is None
            assert (await db.get(TaskRun, job.task_run_id)).status == "running"
    provider.assert_not_called()


async def test_telegram_metadata_pin_rechecks_run_principal(workspace, provider):
    receipt = await _manual(workspace)
    tenant = workspace.tenants[0].id
    # Isolate the metadata boundary with a synthetic queued pin. This does
    # not open a Telegram grant, decrypt a session or authorize source access.
    selection = SourceGrantSelection(1, tenant, 2, "synthetic", workspace.user.id, 3, 4)
    async with async_session_maker() as db, db.begin():
        job = await db.get(Job, receipt.job_id)
        job.payload = {
            "source_ids": [1],
            "_telegram_source_grants": {"1": {**asdict(selection), "authorization_id": 5}},
        }
    claim = JobClaim.capture(await JobManager.claim_job(receipt.job_id))
    with workspace.scope():
        async with without_schedules(seal=True):
            async with async_session_maker() as db:
                pin = await _capture_execution(db, selection, claim)
                assert pin.actor_id == workspace.user.id and pin.payer_account_id is None
                await _check_execution(db, pin, lock=True)
            async with async_session_maker() as db, db.begin():
                (await db.get(TaskRun, receipt.run_id)).principal_id = workspace.other_user.id
            async with async_session_maker() as db:
                with pytest.raises(AuthorizationUnavailable):
                    await _check_execution(db, pin, lock=True)
                with pytest.raises(AuthorizationUnavailable):
                    await _capture_execution(db, selection, claim)
    provider.assert_not_called()


@pytest.mark.parametrize("change", ["none", "revoked", "payer", "started"])
async def test_admitted_occurrence_crosses_storage_fence_once(workspace, provider, change):
    tenant = workspace.tenants[0].id
    task, revision, _ = await _publish(workspace, scheduled=True)
    with workspace.scope():
        trigger = await task_trigger_service.configure(
            task.id, revision=revision.revision, expected_version=revision.task_version, enabled=True
        )
    due = trigger.next_due_at
    with tenant_scope(tenant):
        results = await asyncio.gather(*(task_trigger_service.tick(tenant, due) for _ in range(2)))
        assert sum(item["enqueued"] for item in results) == 1
    async with async_session_maker() as db, db.begin():
        run = (await db.scalars(select(TaskRun).filter_by(task_id=task.id))).one()
        assert run.principal_id == workspace.user.id and run.payer_user_id is None
        assert run.occurrence_at == due
        if change == "revoked":
            member = await db.scalar(select(TenantUser).filter_by(tenant_id=tenant, user_id=workspace.user.id))
            member.is_active = False
        elif change == "payer":
            run.payer_user_id = workspace.other_user.id
        elif change == "started":
            run.result = {"steps": {"read": {"status": "started"}}}
    async with without_schedules(seal=True):
        job = await JobManager.claim_job(run.job_id, now=due)
        assert job.agent_task_id is None and job.initiated_by_user_id == run.principal_id
        outcome = await _execute_claimed(job)
        if change == "none":
            provider.assert_called_once()
            assert outcome["status"] == "done"
        else:
            provider.assert_not_called()
            assert outcome["status"] == "failed"
        async with async_session_maker() as db:
            stored = await db.get(TaskRun, run.id)
            assert stored.status == outcome["status"]
            if change == "none":
                assert stored.result["coverage"] == "complete"
            else:
                assert (
                    stored.result["code"]
                    == {
                        "revoked": "task_authorization_lost",
                        "payer": "payer_unavailable",
                        "started": "task_step_outcome_requires_review",
                    }[change]
                )
    with tenant_scope(tenant):
        assert (await task_trigger_service.tick(tenant, due))["enqueued"] == 0
    async with async_session_maker() as db:
        after = (await db.scalars(select(TaskRun).filter_by(task_id=task.id))).one()
        assert (after.id, after.job_id, after.result) == (run.id, job.id, stored.result)
        assert (await db.get(TaskTrigger, trigger.trigger_id)).next_due_at > due
        assert (await db.get(Job, job.id)).attempts == 1


async def test_quarantine_never_projects_a_canonical_run_onto_a_legacy_schedule(workspace, provider):
    receipt = await _manual(workspace)
    job = await JobManager.claim_job(receipt.job_id)
    async with async_session_maker() as db, db.begin():
        legacy = AgentTask(tenant_id=job.tenant_id, name="AG", cron_expr="@once", job_type="collect")
        db.add(legacy)
        await db.flush()
        row = await db.get(Job, job.id)
        row.agent_task_id = legacy.id
        row.locked_at = datetime.now(timezone.utc) - timedelta(hours=2)
    with tenant_scope(job.tenant_id):
        assert await JobManager().reap_stale(timeout_minutes=30) == 1
    async with async_session_maker() as db:
        assert (await db.get(TaskRun, receipt.run_id)).status == "unknown"
        untouched = await db.get(AgentTask, legacy.id)
        assert untouched.last_status is None and untouched.last_error is None and untouched.last_run_at is None
    provider.assert_not_called()
