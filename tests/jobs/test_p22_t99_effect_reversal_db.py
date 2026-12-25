"""Compare legacy and native rate clocks without transferring either ledger."""

import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import JobClaim
from app.jobs.dispatcher import _execute_claimed
from app.models import BotAction
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskEffectReceipt, TaskRun
from app.services import task_run_effect_claim
from app.services.social.guards import GuardsChecker
from app.services.task_run_admission import task_run_service
from app.services.task_run_effect_claim import DRILL_SCHEMA, reserve_effect, synthetic_effect_sink
from app.types import BotActionStatus
from tests.jobs.test_p22_t99_effect_claim_db import _admit, _execute
from tests.shared.legacy_schedules import AgentTask
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t99_effect_claim_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(scope="session", autouse=True)
async def private_reversal_target():
    if os.getenv("P22_T99_REVERSAL_DRILL") != "1" or require_isolated_schema() != DRILL_SCHEMA:
        pytest.skip("Requires an explicitly disposable T99 reversal database")
    assert not settings.NATIVE_EFFECT_REHEARSAL_ENABLED
    async with async_session_maker() as session:
        assert await session.scalar(
            text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''")
        )
        assert await session.scalar(text('SELECT version_num FROM "t99_effect_drill".alembic_version')) == "0187"


async def _legacy_observation(workspace, created, started, unresolved):
    # Fixture history only, not a legacy worker replay or a derived native ID.
    tenant = workspace.tenants[0].id
    async with async_session_maker() as session, session.begin():
        task = AgentTask(
            tenant_id=tenant,
            name="Historical fixture",
            cron_expr="0 9 * * *",
            job_type="analyze",
            is_active=False,
            dry_run=True,
            rate_limit_per_hour=1,
            cooldown_seconds=3600,
        )
        session.add(task)
        await session.flush()
        session.add(
            BotAction(
                tenant_id=tenant,
                agent_task_id=task.id,
                created_at=created,
                executed_at=None if unresolved else started,
                status=BotActionStatus.UNKNOWN if unresolved else BotActionStatus.EXECUTED,
                dry_run=True,
            )
        )
    with workspace.scope():
        manager = BotAction.objects
        count = await manager.count_actions_in_window(agent_task_id=task.id, hours=1)
        latest = await manager.get_last_action_time(agent_task_id=task.id)
        allowed, reason = await GuardsChecker(manager).check(task)
    assert count == 0 and latest == (None if unresolved else started)
    return allowed, reason


@pytest.mark.parametrize(
    "minutes,unresolved,legacy_open,native_code",
    [
        pytest.param(65, False, False, "effect_rehearsal_rate", id="creation-expired-start-counts"),
        pytest.param(120, False, True, "effect_rehearsal_cooldown", id="equal-counts-different-cooldown"),
        pytest.param(120, True, True, "task_step_outcome_requires_review", id="aged-uncertain-still-held"),
        pytest.param(124, False, True, None, id="settled-both-windows-expired"),
    ],
)
async def test_reversal_decisions(
    workspace, vk_sources, simulator, monkeypatch, minutes, unresolved, legacy_open, native_code
):
    # Translate both histories to the same UTC observation. The legacy checker
    # uses the real wall clock, so check it first, away from equality; move only
    # the native capacity clock, never workspace authorization or Job leases.
    probe = datetime.now(timezone.utc)
    created = probe - timedelta(minutes=minutes)
    started = created + timedelta(minutes=59)
    settled = started + timedelta(minutes=4)
    allowed, reason = await _legacy_observation(workspace, created, started, unresolved)
    assert allowed is legacy_open
    if not allowed:
        assert reason.startswith("Cooldown active:")

    now = created

    async def decision_clock(_session):
        return now

    async def fixture_sink(key):
        nonlocal now
        if key == first_key:
            now = settled
            if unresolved:
                return None
        return key

    monkeypatch.setattr(task_run_effect_claim, "_effect_now", decision_clock)
    simulator.side_effect = fixture_sink
    with synthetic_effect_sink(simulator):
        task, ref, first = await _admit(workspace, vk_sources[0], cooldown=3600)
        job = await JobManager.claim_job(first.job_id)
        assert job is not None
        claim = JobClaim.capture(job)
        with tenant_scope(claim.tenant_id):
            first_key = await reserve_effect(claim)
        simulator.assert_not_called()
        now = started
        assert (await _execute_claimed(job))["status"] == ("failed" if unresolved else "done")
        simulator.assert_awaited_once_with(first_key)

        now = probe
        with workspace.scope():
            successor = await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key="reversal-probe"
            )
        assert (await _execute(successor))["status"] == ("failed" if native_code else "done")

    async with async_session_maker() as session:
        rows = list(
            await session.scalars(
                select(TaskEffectReceipt)
                .where(
                    TaskEffectReceipt.tenant_id == claim.tenant_id,
                    TaskEffectReceipt.task_id == task.id,
                )
                .order_by(TaskEffectReceipt.id)
            )
        )
        result = await session.get(TaskRun, successor.run_id)
        assert (result.result or {}).get("code") == native_code
    assert len(rows) == (1 if native_code else 2)
    first_row = rows[0]
    assert (first_row.effect_key, first_row.run_id, first_row.job_id, first_row.revision, first_row.principal_id) == (
        first_key,
        first.run_id,
        first.job_id,
        ref.revision,
        workspace.user.id,
    )
    assert (first_row.reserved_at, first_row.started_at, first_row.settled_at) == (
        created,
        started,
        None if unresolved else settled,
    )
    assert first_row.state == ("started" if unresolved else "settled")
    if native_code:
        simulator.assert_awaited_once_with(first_key)
    else:
        second = rows[1]
        assert (second.run_id, second.job_id, second.state) == (successor.run_id, successor.job_id, "settled")
        assert second.effect_key != first_key and simulator.await_count == 2
        assert simulator.await_args.args == (second.effect_key,)
