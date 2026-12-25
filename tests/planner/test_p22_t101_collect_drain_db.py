"""A committed Job and TaskRun may still have a worker in post-commit projection."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from multiprocessing import get_context
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import OutcomeAck
from app.jobs.dispatcher import execute_job
from app.models import Job, Notification, NotificationReceipt, TenantUser
from app.models.billing.billing import TaskBillingPayer
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun, TaskTrigger
from app.services.billing.payer import resolve_scheduled_task_payer
from app.services.monitoring.collector import ContentCollector
from app.services.planner.legacy_migration import LegacyMappingConflict
from app.services.task_run_triggers import task_trigger_service
from app.services.task_run_worker import handle_task_run
from app.tasks.cron import next_run_at
from scripts.rehearse_collect_handoff import reverse
from scripts.rehearse_task_fence import _check_target
from tests.shared.collect_handoff import drill as drill
from tests.shared.collect_handoff import switch_collection
from tests.shared.legacy_admission import LegacyAdmission
from tests.shared.legacy_enqueue import tick_tenant
from tests.shared.legacy_schedules import AgentTask

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
def collect(monkeypatch):
    boundary = AsyncMock(return_value={"staged": 0, "content_hashes": []})
    monkeypatch.setattr(ContentCollector, "collect_from_source", boundary)
    return boundary


async def _admit(workspace, source):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        schedule, armed = await switch_collection(workspace, source)
    due = armed.next_due_at
    with tenant_scope(tenant):
        left, right, legacy = await asyncio.gather(
            task_trigger_service.tick(tenant, due),
            task_trigger_service.tick(tenant, due),
            # The old poller already observed this instant before the switch.
            LegacyAdmission()._admit_task_run(
                schedule, now=due, scheduled=True, expected_next_run_at=due, timezone_name="Europe/Kirov"
            ),
        )
    assert left["enqueued"] + right["enqueued"] == 1 and legacy is None
    assert left["failed"] == right["failed"] == 0
    async with async_session_maker() as db:
        run = (await db.scalars(select(TaskRun).filter_by(tenant_id=tenant))).one()
        job = (await db.scalars(select(Job).filter_by(tenant_id=tenant))).one()
        trigger = await db.get(TaskTrigger, armed.trigger_id)
        following = next_run_at(trigger.cron_expression, trigger.timezone_name, after=due)
        assert trigger.enabled and trigger.next_due_at == following
        assert run.task_id == armed.task_id and run.trigger_id == trigger.id
        assert run.occurrence_at == run.effective_at == job.run_at == due
        assert job.task_run_id == run.id and run.job_id == job.id and job.agent_task_id is None
        assert job.initiated_by_user_id == run.principal_id == trigger.principal_id == workspace.user.id
        assert run.payer_user_id is None  # Collection has no model charge.
    return schedule, armed, run, following


def _restart_scheduler(tenant, due, run_id):
    """A fresh interpreter must find the pending run and consume nothing twice."""

    async def poll():
        async with async_session_maker() as db:
            await _check_target(db)
            run = await db.get(TaskRun, run_id)
            assert run.tenant_id == tenant and run.status == "pending" and run.occurrence_at == due
        with tenant_scope(tenant):
            empty = {"due": 0, "enqueued": 0, "failed": 0}
            assert await task_trigger_service.tick(tenant, due) == empty
            assert await tick_tenant(tenant, due, "Europe/Kirov") == empty

    asyncio.run(poll())


async def _wait_for_projection(blocker, worker):
    # Only this worker can be waiting on our private inbox table.
    wait = text(
        "SELECT EXISTS (SELECT FROM pg_locks WHERE relation = 't12_drill.notifications'::regclass "
        "AND NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
    )
    while not await blocker.scalar(wait):
        assert not worker.done()
        await asyncio.sleep(0.02)


async def test_done_before_worker_return_cannot_restore_writer(drill, workspace, vk_sources, collect):
    schedule, armed, run, following = await _admit(workspace, vk_sources[0])
    tenant = run.tenant_id
    poller = get_context("spawn").Process(target=_restart_scheduler, args=(tenant, armed.next_due_at, run.id))
    poller.start()
    try:
        await asyncio.to_thread(poller.join, 30)
        assert poller.exitcode == 0
    finally:
        if poller.is_alive():
            poller.terminate()
            poller.join()
        poller.close()
    payer = await resolve_scheduled_task_payer(task_id=schedule, tenant_id=tenant)
    assert payer.user_id == workspace.user.id
    claims = await asyncio.gather(*(JobManager.claim_job(run.job_id, now=armed.next_due_at) for _ in range(2)))
    (claimed,) = [job for job in claims if job is not None]
    consent = select(TaskBillingPayer.id, TaskBillingPayer.payer_user_id, TaskBillingPayer.consent_version).filter_by(
        tenant_id=tenant, agent_task_id=schedule
    )
    async with async_session_maker() as db:
        original = (await db.execute(consent)).one()
        assert original.payer_user_id == workspace.user.id
    worker = None
    try:
        async with async_session_maker() as blocker, blocker.begin():
            await blocker.execute(text("LOCK TABLE t12_drill.notifications IN SHARE MODE NOWAIT"))
            worker = asyncio.create_task(execute_job(claimed, handle_task_run))
            await asyncio.wait_for(_wait_for_projection(blocker, worker), timeout=15)
            assert (await blocker.get(Job, run.job_id)).status == "done"
            assert (await blocker.get(TaskRun, run.id)).status == "done"
            assert not worker.done()
            with workspace.scope(), pytest.raises(LegacyMappingConflict, match="worker_receipt_required"):
                await reverse(schedule, expected_task_id=armed.task_id)
            assert not (await blocker.get(AgentTask, schedule)).is_active
            assert (await blocker.get(TaskTrigger, armed.trigger_id)).next_due_at == following
    finally:
        if worker is not None:
            outcome = await asyncio.wait_for(worker, timeout=15)
    assert outcome.acknowledgement == OutcomeAck.DONE and not outcome.notification_projection_failed
    collect.assert_awaited_once()
    assert collect.await_args.args[0].id == vk_sources[0] and collect.await_args.kwargs["run_id"] == run.job_id
    with workspace.scope():
        for wrong in (
            replace(outcome, notification_projection_failed=True),
            replace(outcome, acknowledgement=OutcomeAck.CLAIM_LOST),
            replace(outcome, claim=replace(outcome.claim, task_run_id=run.id + 1)),
            replace(outcome, claim=replace(outcome.claim, attempts=claimed.attempts + 1)),
            replace(outcome, claim=replace(outcome.claim, started_at=claimed.started_at + timedelta(seconds=1))),
        ):
            with pytest.raises(LegacyMappingConflict, match="worker_receipt_required"):
                await reverse(schedule, expected_task_id=armed.task_id, worker_receipt=wrong)
        assert await reverse(schedule, expected_task_id=armed.task_id, worker_receipt=outcome) == following
    restored = await resolve_scheduled_task_payer(task_id=schedule, tenant_id=tenant)
    assert (restored.id, restored.user_id) == (payer.id, payer.user_id)
    async with async_session_maker() as db:
        assert (await db.execute(consent)).one() == original
        old = await db.get(AgentTask, schedule)
        assert old.is_active and old.next_run_at == following
        assert not (await db.get(TaskTrigger, armed.trigger_id)).enabled
        stored = await db.get(TaskRun, run.id)
        assert stored.status == "done" and stored.fingerprint == run.fingerprint and stored.job_id == run.job_id
        assert (
            await db.scalars(
                select(NotificationReceipt.user_id)
                .join(Notification)
                .where(Notification.tenant_id == tenant, Notification.dedup_key == f"task-run:{run.id}:outcome")
            )
        ).all() == [run.principal_id]
    with tenant_scope(tenant):
        assert (await tick_tenant(tenant, armed.next_due_at, "Europe/Kirov"))["enqueued"] == 0
        assert (await task_trigger_service.tick(tenant, following))["enqueued"] == 0
    collect.assert_awaited_once()


async def test_revoked_membership_never_replays_the_consumed_occurrence(drill, workspace, vk_sources, collect):
    schedule, armed, run, following = await _admit(workspace, vk_sources[0])
    job = await JobManager.claim_job(run.job_id, now=armed.next_due_at)
    async with async_session_maker() as db, db.begin():
        member = await db.scalar(select(TenantUser).filter_by(tenant_id=run.tenant_id, user_id=run.principal_id))
        member.is_active = False
    outcome = await execute_job(job, handle_task_run)
    assert outcome.acknowledgement == OutcomeAck.FAILED
    collect.assert_not_called()
    async with async_session_maker() as db, db.begin():
        failed = await db.get(TaskRun, run.id)
        assert failed.status == "failed" and failed.result["code"] == "task_authorization_lost"
        (await db.get(TenantUser, member.id)).is_active = True
    with workspace.scope(), pytest.raises(LegacyMappingConflict, match="unsettled_occurrence"):
        await reverse(schedule, expected_task_id=armed.task_id, worker_receipt=outcome)
    with tenant_scope(run.tenant_id):
        assert (await task_trigger_service.tick(run.tenant_id, run.occurrence_at))["enqueued"] == 0
    async with async_session_maker() as db:
        assert not (await db.get(AgentTask, schedule)).is_active
        assert (await db.get(TaskTrigger, armed.trigger_id)).next_due_at == following
        assert (await db.scalars(select(Job.id).filter_by(tenant_id=run.tenant_id))).all() == [run.job_id]


@pytest.mark.parametrize("drift", ["payer", "checkpoint", "fingerprint", "finished"])
async def test_joined_worker_cannot_override_receipt_drift(drill, workspace, vk_sources, collect, drift):
    schedule, armed, run, following = await _admit(workspace, vk_sources[0])
    claimed = await JobManager.claim_job(run.job_id, now=armed.next_due_at)
    outcome = await execute_job(claimed, handle_task_run)
    assert outcome.acknowledgement == OutcomeAck.DONE
    collect.assert_awaited_once()
    async with async_session_maker() as db, db.begin():
        stored = await db.get(TaskRun, run.id)
        if drift == "finished":
            (await db.get(Job, run.job_id)).finished_at = None
        elif drift == "payer":
            stored.payer_user_id = workspace.other_user.id
        elif drift == "checkpoint":
            stored.checkpoint_encrypted = stored.admitted_inputs_encrypted
        else:
            stored.fingerprint = "0" * 64
    reason = "worker_receipt_required" if drift == "finished" else "unsettled_occurrence"
    with workspace.scope(), pytest.raises(LegacyMappingConflict, match=reason):
        await reverse(schedule, expected_task_id=armed.task_id, worker_receipt=outcome)
    async with async_session_maker() as db:
        assert not (await db.get(AgentTask, schedule)).is_active
        assert (await db.get(TaskTrigger, armed.trigger_id)).next_due_at == following
