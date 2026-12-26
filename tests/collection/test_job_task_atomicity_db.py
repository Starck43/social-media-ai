"""PostgreSQL transaction proofs for the canonical Job/TaskRun pair."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from app.core import database as database_module
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs import dispatcher
from app.jobs.claim_outcomes import JobClaim, OutcomeAck
from app.models import Job
from app.models.managers.job_manager import JobManager
from app.models.planner.task_run import TaskRun
from app.services import task_run_worker
from tests.jobs.test_p22_t101_worker import _manual

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db", "tests.shared.collect_handoff")
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def acquired(workspace):
    receipt = await _manual(workspace)
    with workspace.scope():
        job = await JobManager.claim_job(receipt.job_id)
    assert job is not None
    assert job.task_run_id == receipt.run_id and job.agent_task_id is None
    assert job.initiated_by_user_id == workspace.user.id
    return JobClaim.capture(job)


async def state(claim):
    async with async_session_maker() as db:
        job = await db.get(Job, claim.job_id)
        run = await db.get(TaskRun, claim.task_run_id)
        assert run.job_id == job.id and run.principal_id == claim.initiated_by_user_id
        return (job.status, job.result, job.llm_cost, run.status, run.result)


async def terminal(claim, *, success):
    with tenant_scope(claim.tenant_id):
        if success:
            return await JobManager().mark_done(claim.job_id, result={"ok": True}, llm_cost=0, claim=claim)
        return await JobManager().mark_failed(claim.job_id, "synthetic_failure", allow_retry=False, claim=claim)


async def test_job_and_run_changes_are_invisible_until_the_same_commit(workspace, monkeypatch):
    claim = await acquired(workspace)
    before = await state(claim)
    flushed, commit = asyncio.Event(), asyncio.Event()
    original = task_run_worker.project_job_status

    async def wait_after_flush(session, *args, **kwargs):
        await original(session, *args, **kwargs)
        await session.flush()
        flushed.set()
        await commit.wait()

    monkeypatch.setattr(task_run_worker, "project_job_status", wait_after_flush)
    outcome = asyncio.create_task(terminal(claim, success=True))
    try:
        await asyncio.wait_for(flushed.wait(), timeout=10)
        assert not outcome.done()
        assert await state(claim) == before
    finally:
        commit.set()
        receipt = await asyncio.wait_for(outcome, timeout=10)
    assert receipt.acknowledgement == OutcomeAck.DONE
    assert (await state(claim))[:4] == ("done", {"ok": True}, 0, "done")


@pytest.mark.parametrize("operation", ["terminal_failure", "cancel", "stale"])
async def test_projection_flush_then_error_rolls_back_job_and_run(workspace, monkeypatch, operation):
    claim = await acquired(workspace)
    if operation == "stale":
        async with async_session_maker() as db, db.begin():
            job = await db.get(Job, claim.job_id)
            job.locked_at = datetime.now(timezone.utc) - timedelta(hours=2)
    before = await state(claim)
    original = task_run_worker.project_job_status
    injected = asyncio.CancelledError if operation == "cancel" else RuntimeError
    projected = []

    async def fail_after_flush(session, *args, **kwargs):
        await original(session, *args, **kwargs)
        await session.flush()
        projected.append(args[-1])
        raise injected("injected after canonical projection flush")

    monkeypatch.setattr(task_run_worker, "project_job_status", fail_after_flush)
    with pytest.raises(injected, match="injected after canonical projection flush"):
        if operation == "stale":
            with workspace.scope():
                await JobManager().reap_stale(timeout_minutes=30)
        else:
            await terminal(claim, success=operation == "cancel")
    assert projected == [{"terminal_failure": "failed", "cancel": "done", "stale": "unknown"}[operation]]
    assert await state(claim) == before


async def test_competing_finalizers_commit_one_matching_run_status(workspace):
    claim = await acquired(workspace)
    receipts = await asyncio.wait_for(
        asyncio.gather(terminal(claim, success=True), terminal(claim, success=False)), timeout=20
    )
    winner = next(item for item in receipts if item.acknowledgement != OutcomeAck.CLAIM_LOST)
    loser = next(item for item in receipts if item.acknowledgement == OutcomeAck.CLAIM_LOST)
    assert loser.result is None
    current = await state(claim)
    expected = {OutcomeAck.DONE: "done", OutcomeAck.FAILED: "failed"}[winner.acknowledgement]
    assert current[0] == current[3] == expected


@pytest.mark.parametrize("via_dispatcher", [False, True], ids=["manager", "dispatcher"])
async def test_ack_loss_can_follow_coupled_commit_and_does_not_reopen_claim(workspace, via_dispatcher):
    claim = await acquired(workspace)
    async with async_session_maker() as db:
        job = await db.get(Job, claim.job_id)
    result = {"status": "ok", "llm_cost": 0} if via_dispatcher else {"ok": True}
    commits = []
    handler = AsyncMock(return_value=result)
    canonical_notice, ordinary_notice = AsyncMock(), AsyncMock()

    class AckLossTransaction:
        def __init__(self, transaction):
            self.transaction = transaction

        async def __aenter__(self):
            return await self.transaction.__aenter__()

        async def __aexit__(self, kind, error, traceback):
            value = await self.transaction.__aexit__(kind, error, traceback)
            if kind is None:
                # Only lose the ACK of the coupled outcome, never the dispatcher's initial renewal.
                commits.append(handler.await_count)
                if not via_dispatcher or handler.await_count:
                    raise ConnectionError("injected acknowledgement loss")
            return value

    def factory():
        session = async_session_maker()
        original = session.begin
        session.begin = lambda: AckLossTransaction(original())
        return session

    with (
        patch.object(database_module, "async_session_maker", factory),
        patch.object(dispatcher, "_notify_canonical_run", canonical_notice),
        patch.object(dispatcher, "_notify_job_result", ordinary_notice),
    ):
        if via_dispatcher:
            with pytest.raises(dispatcher.JobOutcomePersistenceError) as failure:
                await dispatcher.execute_job(job, handler, allow_retry=True)
            assert failure.value.error_code == "connection_error"
            handler.assert_awaited_once()
            assert handler.await_args.args[0]["job_id"] == claim.job_id
            assert commits == [0, 1]
            canonical_notice.assert_not_awaited()
            ordinary_notice.assert_not_awaited()
        else:
            with pytest.raises(ConnectionError, match="injected acknowledgement loss"):
                await terminal(claim, success=True)
            assert commits == [0]
    # This injection actually committed; lack of an ACK alone does not prove that.
    committed = await state(claim)
    assert committed[:4] == ("done", result, 0, "done")
    assert await JobManager.claim_job(claim.job_id) is None
    assert (await terminal(claim, success=False)).acknowledgement == OutcomeAck.CLAIM_LOST
    assert await state(claim) == committed
