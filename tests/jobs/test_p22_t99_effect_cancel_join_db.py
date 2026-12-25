"""R4: a terminal run is observable before its one fixture worker has joined."""

import asyncio
import os
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.claim_outcomes import JobClaimLostError
from app.jobs.dispatcher import run_job_now
from app.models import BotAction
from app.models.planner import TaskEffectReceipt, TaskRun
from app.services.planner.legacy_migration import _agent_fingerprint
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_run_effect_claim import DRILL_SCHEMA, synthetic_effect_sink
from scripts.p22_t99_reversal_window import (
    Cohort,
    DrainObservation,
    GuardPolicy,
    NativeEffect,
    WindowCheck,
    check_windows,
)
from tests.jobs.test_p22_t99_effect_claim_db import _admit, _effects
from tests.jobs.test_p22_t99_effect_inventory_db import LOCK_FIXTURE, _fixture_pair, _utc
from tests.shared.legacy_schedules import AgentTask
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t99_effect_claim_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(scope="session", autouse=True)
async def private_cancel_target():
    if os.getenv("P22_T99_CANCEL_JOIN_DRILL") != "1":
        pytest.skip("Requires the dedicated disposable R4 schema")
    assert require_isolated_schema() == DRILL_SCHEMA
    assert not settings.NATIVE_EFFECT_REHEARSAL_ENABLED
    async with async_session_maker() as s:
        assert await s.scalar(text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''"))
        assert TaskRun.__table__.schema == TaskEffectReceipt.__table__.schema == DRILL_SCHEMA
        assert (await s.scalars(text("SELECT version_num FROM t99_effect_drill.alembic_version"))).all() == ["0187"]


async def _cancelled_window(workspace, expected, admission, key, *, joined):
    # Exactly one synthetic pair, run, worker and receipt. The reader never declares
    # a join based on terminal DB state, nor an exact downstream acknowledgement.
    async with async_session_maker() as s, s.begin():
        await s.execute(LOCK_FIXTURE)
        old = await s.get(AgentTask, expected.legacy_task_id)
        assert old.tenant_id == expected.tenant_id and not old.is_active
        with workspace.scope():
            plan = await execution_plan_service.get_plan(expected.task_id, session=s)
            visible = await task_run_service.get_receipt(admission.run_id, session=s)
        assert (visible.task_id, visible.run_id, visible.status) == (expected.task_id, admission.run_id, "cancelled")

        old_policy = GuardPolicy(old.rate_limit_per_hour, old.cooldown_seconds)
        cfg = plan["plan"]["effect_rehearsal"]
        policy = GuardPolicy(cfg["rate_limit_per_hour"], cfg["cooldown_seconds"])
        cohort = Cohort(old.tenant_id, old.id, plan["task_id"], plan["revision"], _agent_fingerprint(old), old_policy)
        runs = select(TaskRun.id, TaskRun.status).where(
            TaskRun.tenant_id == expected.tenant_id, TaskRun.task_id == expected.task_id
        )
        assert (await s.execute(runs)).one() == (admission.run_id, "cancelled")
        assert not (await s.scalars(select(BotAction.id).where(BotAction.agent_task_id == old.id))).all()
        receipts = select(TaskEffectReceipt).where(
            TaskEffectReceipt.tenant_id == expected.tenant_id, TaskEffectReceipt.task_id == expected.task_id
        )
        row = (await s.scalars(receipts)).one()
        assert (row.run_id, row.job_id, row.effect_key) == (admission.run_id, admission.job_id, key)
        assert row.state == "started" and row.started_at is not None and row.settled_at is None
        native = NativeEffect(
            row.tenant_id,
            row.task_id,
            row.revision,
            row.id,
            row.state,
            _utc(row.reserved_at),
            _utc(row.started_at),
            _utc(row.settled_at),
            False,
        )
        now = _utc(await s.scalar(select(func.clock_timestamp())))
        label = sha256(uuid4().bytes).hexdigest()
        observed = DrainObservation(
            cohort=cohort,
            fence=label,
            as_of=now,
            writers_drained=joined,
            inventory_complete=True,
            checkpoint_settled=True,
            legacy_policy=old_policy,
            native_policy=policy,
            legacy=(),
            native=(native,),
        )
        return check_windows(expected, current_fence=label, as_of=now, observed=observed)


@pytest.mark.parametrize("cancel", [True, False], ids=["cancel-no-receipt", "joined-acknowledged-control"])
async def test_terminal_run_is_not_a_worker_join(workspace, vk_sources, simulator, cancel):
    entered, release, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def sink(key):
        try:
            # New session: the worker must have COMMITTED STARTED, not just flushed it.
            (effect,) = await _effects(workspace)
            assert (effect.effect_key, effect.run_id, effect.job_id) == (key, admission.run_id, admission.job_id)
            assert effect.state == "started" and effect.started_at is not None and effect.settled_at is None
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=15)
            return None if cancel else key
        finally:
            exited.set()

    async def execute_once():
        try:
            return await run_job_now(admission.job_id, allow_retry=False)
        except JobClaimLostError as lost:
            return lost

    simulator.side_effect = sink
    with synthetic_effect_sink(simulator):
        task, ref, admission = await _admit(workspace, vk_sources[0])
        expected = await _fixture_pair(workspace, ref) if cancel else None
        worker = asyncio.create_task(execute_once())
        try:
            await asyncio.wait_for(entered.wait(), timeout=15)
            simulator.assert_awaited_once()
            (key,) = simulator.await_args.args
            if cancel:
                with workspace.scope():
                    assert (await task_run_service.get_receipt(admission.run_id)).status == "running"
                    cancel_request = task_run_service.cancel_run(task.id, admission.run_id)
                    cancelled = await asyncio.wait_for(cancel_request, timeout=5)
                assert cancelled.status == "cancelled"
                assert not release.is_set() and not exited.is_set() and not worker.done()
                result = await _cancelled_window(workspace, expected, admission, key, joined=worker.done())
                assert result == WindowCheck("hold", "current_complete_drain_required")
                # Even the fixture database fence has been acquired and released while the sink is waiting.
                assert not exited.is_set() and not worker.done()
        finally:
            release.set()
            outcome = await asyncio.wait_for(worker, timeout=15)
        assert worker.done() and not worker.cancelled() and exited.is_set()
        simulator.assert_awaited_once_with(key)
        if cancel:
            assert isinstance(outcome, JobClaimLostError) and outcome.job_id == admission.job_id
            result = await _cancelled_window(workspace, expected, admission, key, joined=True)
            assert result == WindowCheck("hold", "native_outcome_unverified")
        else:
            assert outcome["status"] == "done"
            with workspace.scope():
                assert (await task_run_service.get_receipt(admission.run_id)).status == "done"
            (effect,) = await _effects(workspace)
            assert effect.effect_key == key and effect.state == "settled"
            assert effect.reserved_at <= effect.started_at <= effect.settled_at
