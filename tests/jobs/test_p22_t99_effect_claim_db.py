"""Private Unix-only real canonical claim, synthetic effect and rate witnesses."""

import asyncio
import json
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import JobClaim, JobClaimLostError
from app.jobs.dispatcher import _execute_claimed
from app.models import BotAction, CollectedItem, LLMAttempt, LLMOutcomeEvent, Source
from app.models.llm.llm_dispatch_receipt import LLMDispatchReceipt
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskEffectReceipt, TaskRun
from app.services import task_run_effect_claim
from app.services.ai.trigger_evaluator import TriggerEvaluator
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.monitoring.collector import ContentCollector
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_run_effect_claim import (
    DRILL_SCHEMA,
    SyntheticAnalysis,
    _advance,
    effect_identity,
    reserve_effect,
    synthetic_effect_sink,
)
from app.services.workspace.task_hub import run_history
from app.types import BotTriggerType
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
def simulator(monkeypatch):
    if require_isolated_schema() != DRILL_SCHEMA:
        pytest.skip("Requires private T99.B socket-only rehearsal schema")
    monkeypatch.setattr(settings, "NATIVE_EFFECT_REHEARSAL_ENABLED", True)
    external = AsyncMock(side_effect=AssertionError("must not call a provider"))
    monkeypatch.setattr(ContentCollector, "collect_from_source", external)

    async def acknowledge(effect_key):
        return effect_key

    sink = AsyncMock(side_effect=acknowledge)
    yield sink
    external.assert_not_called()


async def _admit(
    workspace,
    source_id,
    *,
    dry_run=False,
    cooldown=0,
    filter_config=None,
    bodies=("synthetic first cache row", "synthetic second cache row"),
):
    tenant = workspace.tenants[0].id
    async with async_session_maker() as session, session.begin():
        for body in bodies:
            session.add(
                CollectedItem(
                    tenant_id=tenant,
                    source_id=source_id,
                    platform="vk",
                    content_hash=sha256(body.encode()).hexdigest(),
                    text=body,
                )
            )
    raw = {
        "dry_run": dry_run,
        "bindings": [
            {"name": "cached", "capability": "vk.posts.read", "resource_id": source_id, "vk_access": {"mode": "api"}}
        ],
        "steps": [{"name": "one", "operation": "social.cached", "bindings": ["cached"], "max_items": 5}],
        "effect_rehearsal": {
            **(filter_config or {"keywords": ["synthetic"]}),
            "rate_limit_per_hour": 1,
            "cooldown_seconds": cooldown,
        },
    }
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Isolated T99 canonical rehearsal"))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(raw), require_runnable=True)
        receipt = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="effect-1")
    return task, ref, receipt


async def _effects(workspace):
    tenant = workspace.tenants[0].id
    async with async_session_maker() as session:
        for ledger in (BotAction, LLMAttempt, LLMDispatchReceipt, LLMOutcomeEvent):
            assert await session.scalar(select(func.count(ledger.id)).where(ledger.tenant_id == tenant)) == 0
        return list(
            await session.scalars(
                select(TaskEffectReceipt).where(TaskEffectReceipt.tenant_id == tenant).order_by(TaskEffectReceipt.id)
            )
        )


async def _execute(receipt):
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None
    return await _execute_claimed(job)


async def test_real_claim_invokes_one_nonbillable_simulation_and_replays_receipt(workspace, vk_sources, simulator):
    with synthetic_effect_sink(simulator):
        task, ref, receipt = await _admit(workspace, vk_sources[0])
        contenders = await asyncio.gather(JobManager.claim_job(receipt.job_id), JobManager.claim_job(receipt.job_id))
        winners = [job for job in contenders if job is not None]
        assert len(winners) == 1
        assert (await _execute_claimed(winners[0]))["status"] == "done"
        with workspace.scope():
            replay = await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key="effect-1"
            )
            assert replay.replayed and replay.run_id == receipt.run_id
    [row] = await _effects(workspace)
    simulator.assert_awaited_once_with(row.effect_key)
    assert row.state == "settled" and row.reserved_at <= row.started_at <= row.settled_at
    assert row.task_id == task.id and row.run_id == receipt.run_id and row.principal_id == workspace.user.id
    assert row.claim_attempt == 1 and row.job_id == receipt.job_id
    assert replay.result == {"coverage": "complete", "steps": {"one": {"status": "done"}}}

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    from app.core.database import engine

    config = Config("tests/fixtures/historical/alembic.ini")
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        # A failing witness must not drop the table. The outer transaction
        # rolls back on an unexpected success as well as on any other failure.
        with pytest.raises(RuntimeError, match="Cannot remove a recorded native rehearsal receipt"):
            with connection.begin_nested():
                command.downgrade(config, "0186")
        assert connection.scalar(text('SELECT version_num FROM "t99_effect_drill".alembic_version')) == "0187"
    [retained] = await _effects(workspace)
    assert retained.effect_key == row.effect_key and retained.state == "settled"


async def test_two_exact_reservations_contend_at_one_rolling_slot(workspace, vk_sources, simulator):
    with synthetic_effect_sink(simulator):
        _, _, receipt = await _admit(workspace, vk_sources[0])
        job = await JobManager.claim_job(receipt.job_id)
        assert job is not None
        claim = JobClaim.capture(job)

        async def contend(position):
            with tenant_scope(claim.tenant_id):
                return await reserve_effect(claim, position=position)

        outcomes = await asyncio.gather(contend(0), contend(1), return_exceptions=True)
    [row] = await _effects(workspace)
    assert row.state == "reserved" and row.effect_key in outcomes
    refusals = [x for x in outcomes if isinstance(x, ExecutionPlanError)]
    assert len(refusals) == 1 and str(refusals[0]) == "effect_rehearsal_rate"
    simulator.assert_not_called()


async def test_rolling_hour_follows_effective_start_after_late_reservation(
    workspace, vk_sources, simulator, monkeypatch
):
    async with async_session_maker() as session:
        reserved_at = await session.scalar(select(func.clock_timestamp()))
    now = reserved_at

    async def effect_now(_session):
        return now

    # Freeze only the rate decision clock; Job ownership/claims and the
    # actual committed worker/receipt path continue using normal clocks.
    monkeypatch.setattr(task_run_effect_claim, "_effect_now", effect_now)
    with synthetic_effect_sink(simulator):
        task, ref, first = await _admit(workspace, vk_sources[0], cooldown=0)
        job = await JobManager.claim_job(first.job_id)
        assert job is not None
        claim = JobClaim.capture(job)
        with tenant_scope(claim.tenant_id):
            first_key = await reserve_effect(claim)
        [reserved] = await _effects(workspace)
        assert reserved.state == "reserved" and reserved.reserved_at == reserved_at and reserved.started_at is None
        simulator.assert_not_called()

        first_start = now = reserved_at + timedelta(minutes=59)
        assert (await _execute_claimed(job))["status"] == "done"
        [settled] = await _effects(workspace)
        assert settled.state == "settled" and settled.reserved_at == reserved_at and settled.started_at == first_start
        simulator.assert_awaited_once_with(first_key)

        # The reservation has aged out, but the first start was just over a
        # minute ago. No cooldown masks the rolling start guard here.
        now = reserved_at + timedelta(hours=1, seconds=1)
        with workspace.scope():
            second = await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key="effect-2"
            )
        assert (await _execute(second))["status"] == "failed"
        async with async_session_maker() as session:
            run = await session.get(TaskRun, second.run_id)
            assert run.result["code"] == "effect_rehearsal_rate"
        assert len(await _effects(workspace)) == 1
        simulator.assert_awaited_once_with(first_key)

        now = first_start + timedelta(hours=1, seconds=1)
        with workspace.scope():
            successor = await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key="effect-3"
            )
        assert (await _execute(successor))["status"] == "done"
    first_row, successor_row = await _effects(workspace)
    assert first_row.run_id == first.run_id and successor_row.run_id == successor.run_id
    assert successor_row.started_at == now and successor_row.state == "settled"
    assert simulator.await_count == 2
    simulator.assert_has_awaits([call(first_row.effect_key), call(successor_row.effect_key)])


@pytest.mark.parametrize("block", ["cancel", "disable"])
async def test_rechecks_authority_and_live_job_between_reservation_and_start(workspace, vk_sources, simulator, block):
    with synthetic_effect_sink(simulator):
        task, _, receipt = await _admit(workspace, vk_sources[0])
        job = await JobManager.claim_job(receipt.job_id)
        assert job is not None
        claim = JobClaim.capture(job)
        with tenant_scope(claim.tenant_id):
            key = await reserve_effect(claim)
        with workspace.scope():
            if block == "cancel":
                stopped = await task_run_service.cancel_run(task.id, receipt.run_id)
                assert stopped.status == "cancelled"
                expected = pytest.raises(JobClaimLostError)
            else:
                source = await Source.objects.update_by_id(vk_sources[0], is_active=False)
                assert not source.is_active
                expected = pytest.raises(ExecutionPlanError, match="resource_unavailable")
        with tenant_scope(claim.tenant_id), expected:
            await _advance(claim, key, position=0)
    [row] = await _effects(workspace)
    assert row.state == "reserved" and row.started_at is None
    simulator.assert_not_called()


async def test_unknown_after_committed_start_holds_new_run_without_a_second_effect(workspace, vk_sources, simulator):
    simulator.side_effect = None
    simulator.return_value = None
    with synthetic_effect_sink(simulator):
        task, ref, first = await _admit(workspace, vk_sources[0])
        assert (await _execute(first))["status"] == "failed"
        with workspace.scope():
            second = await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key="effect-2"
            )
        assert (await _execute(second))["status"] == "failed"
    [row] = await _effects(workspace)
    assert row.state == "started" and row.started_at is not None and row.settled_at is None
    assert row.run_id == first.run_id
    simulator.assert_awaited_once_with(row.effect_key)
    async with async_session_maker() as session:
        run = await session.get(TaskRun, second.run_id)
        assert run.result["code"] == "task_step_outcome_requires_review"


async def test_dry_run_has_no_reservation_or_sink(workspace, vk_sources, simulator):
    with synthetic_effect_sink(simulator):
        _, _, receipt = await _admit(workspace, vk_sources[0], dry_run=True)
        assert (await _execute(receipt))["status"] == "done"
    assert await _effects(workspace) == []
    simulator.assert_not_called()


async def test_old_settled_fixture_clears_hourly_window_but_not_configured_cooldown(workspace, vk_sources, simulator):
    with synthetic_effect_sink(simulator):
        task, _, receipt = await _admit(workspace, vk_sources[0], cooldown=7200)
        tenant = workspace.tenants[0].id
        async with async_session_maker() as session, session.begin():
            historical = (await session.scalar(select(func.clock_timestamp()))) - timedelta(minutes=90)
            # Synthetic pre-existing settled evidence, not a rewritten active claim.
            session.add(
                TaskEffectReceipt(
                    tenant_id=tenant,
                    task_id=task.id,
                    run_id=8100,
                    revision=1,
                    principal_id=workspace.user.id,
                    job_id=8101,
                    claim_attempt=1,
                    claim_started_at=historical,
                    step_name="one",
                    effect_key="a" * 64,
                    intent_digest="b" * 64,
                    state="settled",
                    reserved_at=historical,
                    started_at=historical,
                    settled_at=historical,
                )
            )
        assert (await _execute(receipt))["status"] == "failed"
    [historical] = await _effects(workspace)
    assert historical.run_id == 8100
    simulator.assert_not_called()
    async with async_session_maker() as session:
        run = await session.get(TaskRun, receipt.run_id)
        assert run.result["code"] == "effect_rehearsal_cooldown"


@pytest.mark.parametrize(
    "kind,params,target",
    [
        ("KEYWORD_MATCH", {"keywords": ["urgent", "help"], "mode": "all"}, 0),
        ("USER_MENTION", {"usernames": ["@team"]}, 1),
        ("USER_MENTION", {"usernames": ["@teams"]}, None),
        ("ACTIVITY_SPIKE", {"baseline_period_hours": 12, "spike_multiplier": 2}, 0),
        ("ACTIVITY_SPIKE", {"baseline_period_hours": 12, "spike_multiplier": 3}, None),
        ("SENTIMENT_THRESHOLD", {"threshold": 0.3, "direction": "below"}, 1),
        ("SENTIMENT_THRESHOLD", {"threshold": 0.2, "direction": "below"}, None),
        ("SENTIMENT_THRESHOLD", {"threshold": 0.2, "direction": "above"}, 0),
    ],
)
async def test_t85_trigger_parity_through_claimed_worker(workspace, vk_sources, simulator, kind, params, target):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    config = params if kind == "KEYWORD_MATCH" else {"condition": {"kind": kind, **params}}
    with synthetic_effect_sink(simulator):
        task, ref, admitted = await _admit(
            workspace, source, filter_config=config, bodies=("Urgent help", "Help @team")
        )
    async with async_session_maker() as s:
        items = [
            dict(id=i, text=body)
            for i, body in (
                await s.execute(
                    select(CollectedItem.id, CollectedItem.text)
                    .filter_by(tenant_id=tenant, source_id=source)
                    .order_by(CollectedItem.id)
                )
            ).all()
        ]
    scores = (0.3, 0.2)
    legacy = SimpleNamespace(trigger_type=BotTriggerType[kind], trigger_config=params)
    evaluator = TriggerEvaluator()
    baseline = AsyncMock(return_value=1)
    evaluator._get_baseline_content_count = baseline
    candidates = await evaluator.should_analyze(items, legacy)
    eligible = [
        item
        for item in candidates
        if await evaluator.should_act({"sentiment": {"score": scores[items.index(item)]}}, legacy)
    ]
    if kind == "ACTIVITY_SPIKE":
        baseline.assert_awaited_once_with(hours=12)
    else:
        baseline.assert_not_called()
    assert (items.index(eligible[0]) if eligible else None) == target
    analysis = SyntheticAnalysis(effect_identity(tenant, admitted.run_id, source, items), 12, 1, scores)
    with synthetic_effect_sink(simulator, analysis=analysis):
        assert (await _execute(admitted))["status"] == "done"
        with workspace.scope():
            replay = await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key="effect-1"
            )
            assert replay.replayed and replay.run_id == admitted.run_id
            (card,) = await run_history(task.id)
    effects = await _effects(workspace)
    if target is None:
        assert not effects
        simulator.assert_not_called()
        assert "Действие пропущено" in card["effect_decision"]
    else:
        (row,) = effects
        expected = effect_identity("t99-fixture-effect-v1", tenant, admitted.run_id, "one", source, eligible[0]["id"])
        assert row.effect_key == expected and row.state == "settled"
        simulator.assert_awaited_once_with(expected)
        assert "Действие смоделировано" in card["effect_decision"]
    assert "Лимит в час — 1" in card["effect_decision"]
    assert "@team" not in json.dumps(card, default=str)


@pytest.mark.parametrize("signal", [None, SyntheticAnalysis("other-batch", scores=(0.1, 0.2))])
async def test_unverified_postfilter_cannot_act(workspace, vk_sources, simulator, signal):
    config = {"condition": {"kind": "SENTIMENT_THRESHOLD", "direction": "below", "threshold": 0.7}}
    with synthetic_effect_sink(simulator, analysis=signal):
        task, _, admission = await _admit(workspace, vk_sources[0], filter_config=config)
        assert (await _execute(admission))["status"] == "failed"
    assert not await _effects(workspace)
    simulator.assert_not_called()
    with workspace.scope():
        assert "effect_decision" not in (await run_history(task.id))[0]


async def test_same_target_with_changed_sentiment_cannot_advance_reservation(workspace, vk_sources, simulator):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    condition = {"kind": "SENTIMENT_THRESHOLD", "threshold": 0.5, "direction": "below"}
    with synthetic_effect_sink(simulator):
        _, _, run = await _admit(workspace, source, filter_config={"condition": condition})
    job = await JobManager.claim_job(run.job_id)
    claim = JobClaim.capture(job)
    async with async_session_maker() as s:
        items = [
            dict(id=i, text=body)
            for i, body in (
                await s.execute(
                    select(CollectedItem.id, CollectedItem.text)
                    .filter_by(tenant_id=tenant, source_id=source)
                    .order_by(CollectedItem.id)
                )
            ).all()
        ]
    batch = effect_identity(tenant, run.run_id, source, items)
    with tenant_scope(tenant):
        with synthetic_effect_sink(simulator, analysis=SyntheticAnalysis(batch, scores=(0.1, 0.9))):
            key = await reserve_effect(claim)
        for changed in ((0.2, 0.9), (0.6, 0.9)):
            with synthetic_effect_sink(simulator, analysis=SyntheticAnalysis(batch, scores=changed)):
                with pytest.raises(ExecutionPlanError, match="task_step_outcome_requires_review"):
                    await _advance(claim, key, position=0)
    (effect,) = await _effects(workspace)
    assert effect.effect_key == key and effect.state == "reserved"
    simulator.assert_not_called()
