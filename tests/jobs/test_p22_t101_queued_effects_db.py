"""Check sealed dry-run proposals at the T85 reversal fence, without transport."""

import asyncio
import os

import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import AgentTask, BotAction
from app.models.planner import Task, TaskEffectReceipt
from app.services.social.guards import GuardsChecker
from app.services.task_run_admission import task_run_service
from app.services.task_run_effect_claim import DRILL_SCHEMA, synthetic_effect_sink
from app.types import BotActionStatus
from tests.jobs.test_p22_t99_effect_claim_db import _admit, _execute
from tests.jobs.test_p22_t99_effect_inventory_db import _fixture_pair, _inspect
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t99_effect_claim_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(scope="session", autouse=True)
async def private_queue_target():
    if os.getenv("P22_T101_QUEUE_DRILL") != "1":
        pytest.skip("Requires a disposable T101 queue database")
    assert require_isolated_schema() == DRILL_SCHEMA
    assert not settings.NATIVE_EFFECT_REHEARSAL_ENABLED
    async with async_session_maker() as session:
        assert await session.scalar(
            text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''")
        )
        assert (await session.scalars(text("SELECT version_num FROM t99_effect_drill.alembic_version"))).all() == [
            "0188"
        ]


async def test_sealed_queue_blocks_handback_and_replays_once(workspace, vk_sources, simulator):
    # One joined native observation, then discover a legacy proposal during drain.
    with synthetic_effect_sink(simulator):
        task, ref, admission = await _admit(workspace, vk_sources[0])
        cohort = await _fixture_pair(workspace, ref)
        assert (await _execute(admission))["status"] == "done"
    simulator.assert_awaited_once()
    (key,) = simulator.await_args.args
    async with async_session_maker() as session:
        effect = (await session.scalars(select(TaskEffectReceipt).filter_by(run_id=admission.run_id))).one()
        assert effect.state == "settled" and effect.effect_key == key
        version = (await session.get(Task, task.id)).version

    manager = BotAction.objects
    proposal = dict(
        idempotency_key="synthetic-queued-action",
        origin="task",
        agent_task_id=cohort.legacy_task_id,
        source_id=vk_sources[0],
        capability="synthetic.queue",
        target_ref="opaque",
        payload={"simulation": True},
    )
    with workspace.scope():
        action, created = await manager.propose(**proposal)
        assert created and action.dry_run and action.status == BotActionStatus.PENDING

    async def check_queue(status):
        result, legacy, native = await _inspect(
            workspace,
            cohort,
            terminal_runs=((admission.run_id, "done"),),
            acknowledgement=(
                cohort.tenant_id,
                task.id,
                ref.revision,
                effect.id,
                admission.run_id,
                admission.job_id,
                key,
            ),
            return_version=version,
            challenge=True,
        )
        (prior,) = legacy
        (receipt,) = native
        assert (prior.action_id, prior.task_id, prior.status) == (action.id, cohort.legacy_task_id, status.name)
        assert receipt.receipt_id == effect.id and receipt.exact_receipt_verified
        if status == BotActionStatus.EXECUTED:
            assert result.outcome == "wait"
        else:
            assert (result.outcome, result.reason) == ("hold", "legacy_outcome_unverified")
        async with async_session_maker() as session:
            assert not (await session.get(AgentTask, cohort.legacy_task_id)).is_active
            assert (await session.get(Task, task.id)).paused_at is None
        with workspace.scope():
            replay, inserted = await manager.propose(**proposal)
            assert not inserted and replay.id == action.id and replay.status == status
            assert replay.agent_task_id == replay.origin_snapshot["agent_task_id"] == cohort.legacy_task_id
            assert replay.dry_run and manager.fingerprint(replay) == replay.payload_hash == action.payload_hash
            allowed, _ = await GuardsChecker(manager).check_for_action(replay)
            assert allowed is (status == BotActionStatus.PENDING)

    await check_queue(BotActionStatus.PENDING)
    with workspace.scope(1), pytest.raises(PermissionError, match="outside origin workspace"):
        await manager.propose(**proposal)
    with workspace.scope():
        assert await manager.approve_action(action.id, expected_payload_hash=action.payload_hash)
    await check_queue(BotActionStatus.APPROVED)
    with workspace.scope():
        claims = await asyncio.gather(manager.claim_action(action.id), manager.claim_action(action.id))
        ((claimed, token),) = [claim for claim in claims if claim is not None]
        assert claimed.dry_run and claimed.attempts == 1
    await check_queue(BotActionStatus.CLAIMED)
    with workspace.scope():
        done = await manager.mark_executed(action.id, claim_token=token)
        assert done.result == {"dry_run": True, "simulation_only": True, "success": True}
        assert [item["to"] for item in done.history] == ["APPROVED", "CLAIMED", "EXECUTED"]
        assert await manager.mark_executed(action.id, claim_token=token) is None
        with pytest.raises(ValueError, match="different intent"):
            await manager.propose(**{**proposal, "payload": {"simulation": False}})
    await check_queue(BotActionStatus.EXECUTED)
    with workspace.scope(), synthetic_effect_sink(simulator):
        replay = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="effect-1")
        assert replay.replayed and replay.run_id == admission.run_id
    simulator.assert_awaited_once_with(key)
