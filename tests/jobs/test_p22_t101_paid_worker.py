"""Canonical personal admission under stale queue authority on the T99 disposable database."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import selectinload

from app.core.database import async_session_maker
from app.jobs import progress
from app.jobs.claim_outcomes import JobClaim
from app.jobs.dispatcher import _execute_claimed
from app.models import (
    AgentScenario,
    CollectedItem,
    Job,
    LLMAttempt,
    LLMDispatchReceipt,
    LLMModel,
    PersonalBillingAccount,
    PersonalLLMDispatch,
    TenantUser,
    WorkspaceRole,
)
from app.models.billing.ledger import PersonalLLMBudgetDay, PersonalLLMLedgerEntry, PersonalLLMReservation
from app.models.managers.job_manager import JobManager
from app.models.managers.personal_billing_manager import PersonalBillingUnavailable
from app.models.planner import TaskRun
from app.services.ai import llm_client
from app.services.ai.attempt_journal import attempt_key
from app.services.billing.personal_ledger import reserve_personal_dispatch
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.task_run_admission import task_run_service
from scripts.p22_t99_paid_analysis import reconcile_analysis
from tests.jobs.test_p22_t99_effect_settlement_db import DRILL, _pending_response, _plan, _rows
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t99_effect_settlement_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@asynccontextmanager
async def _park_empty_schedules():
    # T99's immutable settlement fixtures require their own socket-only
    # cluster. Never relax the separate t12_drill runtime exception here.
    assert require_isolated_schema() == DRILL == "t99_settlement_drill"
    async with async_session_maker() as db, db.begin():
        assert await db.scalar(text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''"))
        await db.execute(text("SET LOCAL lock_timeout = '2s'"))
        await db.execute(text("CREATE SCHEMA t101_hold"))
        await db.execute(
            text(
                "LOCK TABLE t99_settlement_drill.agent_tasks, t99_settlement_drill.agent_task_sources IN ACCESS EXCLUSIVE MODE"
            )
        )
        assert not await db.scalar(text("SELECT EXISTS (SELECT FROM t99_settlement_drill.agent_tasks)"))
        await db.execute(
            text(
                "ALTER TABLE t99_settlement_drill.jobs ADD CONSTRAINT t101_jobs_without_schedules CHECK (agent_task_id IS NULL)"
            )
        )
        for table in ("agent_task_sources", "agent_tasks"):
            await db.execute(text(f"ALTER TABLE t99_settlement_drill.{table} SET SCHEMA t101_hold"))
    try:
        async with async_session_maker() as db:
            for table in ("agent_task_sources", "agent_tasks"):
                assert await db.scalar(text("SELECT to_regclass(:name) IS NULL"), {"name": f"{DRILL}.{table}"})
        yield
    finally:
        async with async_session_maker() as db, db.begin():
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            for table in ("agent_tasks", "agent_task_sources"):
                await db.execute(text(f"ALTER TABLE t101_hold.{table} SET SCHEMA t99_settlement_drill"))
            await db.execute(text("ALTER TABLE t99_settlement_drill.jobs DROP CONSTRAINT t101_jobs_without_schedules"))
            await db.execute(text("DROP SCHEMA t101_hold"))


@pytest.mark.parametrize(
    "change",
    [
        "unbound",
        "cancelled",
        "generation",
        "job_actor",
        "run_payer",
        "run_status",
        "membership",
        "role",
        "account",
        "wrong_job",
        "wrong_actor",
        "no_job",
        "no_actor",
        "legacy",
    ],
)
async def test_stale_step_cannot_reserve_a_personal_dispatch(world, change):
    task, ref = await _plan(world)
    with world.scope():
        admitted = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="ah")
    job = await JobManager.claim_job(admitted.job_id)
    claim = JobClaim.capture(job)
    execution = dict(job_id=job.id, initiated_by_user_id=world.user, source_id=world.source)
    async with async_session_maker() as db, db.begin():
        model = (
            await db.scalars(
                select(LLMModel).filter_by(owner_user_id=world.user).options(selectinload(LLMModel.provider))
            )
        ).one()
        current = await db.get(Job, job.id)
        run = await db.get(TaskRun, admitted.run_id)
        assert job.agent_task_id is None and run.principal_id == run.payer_user_id == world.user
        if change == "cancelled":
            current.status = run.status = "cancelled"
        elif change == "generation":
            current.started_at += timedelta(seconds=1)
        elif change == "job_actor":
            current.initiated_by_user_id = None
        elif change == "run_payer":
            run.payer_user_id = None
        elif change == "run_status":
            run.status = "unknown"
        elif change in ("membership", "role"):
            member = (await db.scalars(select(TenantUser).filter_by(tenant_id=world.tenant, user_id=world.user))).one()
            if change == "role":
                member.role_id = await db.scalar(select(WorkspaceRole.id).filter_by(codename="viewer"))
            else:
                member.is_active = False
        elif change == "account":
            (await db.get(PersonalBillingAccount, world.account)).is_active = False
        elif change == "wrong_job":
            execution["job_id"] += 1
        elif change == "wrong_actor":
            execution["initiated_by_user_id"] += 1
        elif change == "no_job":
            del execution["job_id"]
        elif change == "no_actor":
            del execution["initiated_by_user_id"]
        elif change == "legacy":
            execution["agent_task_id"] = task.id

    # Bind the generation actually acquired before the drift, just as the
    # dispatcher does. Stop at the real reservation boundary, before HTTP.
    token = progress.bind(progress.ProgressSession(claim)) if change != "unbound" else None
    try:
        with world.scope(), pytest.raises(PersonalBillingUnavailable):
            await reserve_personal_dispatch(
                model,
                purpose="analysis",
                stage="text_analysis",
                execution=execution,
                request_shape=dict(
                    adapter="openai_chat_completions",
                    provider_name=model.provider.name,
                    model_id=model.model_id,
                    has_media=False,
                    uses_tools=False,
                    requested_output_tokens=16,
                ),
            )
    finally:
        if token is not None:
            progress.unbind(token)
    async with async_session_maker() as db:
        for row in (LLMDispatchReceipt, PersonalLLMDispatch):
            assert await db.scalar(select(row.id).filter_by(tenant_id=world.tenant)) is None
        for row in (PersonalLLMBudgetDay, PersonalLLMReservation, PersonalLLMLedgerEntry):
            assert await db.scalar(select(row.id).filter_by(account_id=world.account)) is None
    assert not world.calls


async def test_unknown_dispatch_settles_once_after_schedule_restoration(world):
    async with _park_empty_schedules():
        task, ref, admitted, job, attempt, event, reservation = await _pending_response(world)
        async with async_session_maker() as db, db.begin():
            (await db.get(PersonalBillingAccount, world.account)).is_active = False
        with world.scope(), pytest.raises(ExecutionPlanError, match="^payer_unavailable$"):
            await reconcile_analysis(attempt, event_id=event["event_id"])

    async with async_session_maker() as db, db.begin():
        receipt, personal, _, state, day = await _rows(db, world, job.id)
        assert state.status == "reserved" and day.reserved_usd == reservation.ceiling_usd
        assert receipt.dispatch_id == personal.dispatch_id == attempt.dispatch_id
        assert receipt.agent_task_id is personal.agent_task_id is None
        (await db.get(PersonalBillingAccount, world.account)).is_active = True
    with world.scope():
        results = await asyncio.gather(*(reconcile_analysis(attempt, event_id=event["event_id"]) for _ in range(2)))
        assert sorted(results) == [False, True]
        replay = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="test")
        assert replay.replayed and (replay.run_id, replay.job_id) == (admitted.run_id, job.id)
    async with async_session_maker() as db:
        receipt, personal, _, state, day = await _rows(db, world, job.id)
        entry = (
            await db.scalars(
                select(PersonalLLMLedgerEntry).filter_by(dispatch_id=attempt.dispatch_id, entry_kind="settlement")
            )
        ).one()
        assert entry.account_id == personal.account_id == world.account
        assert entry.utc_day == receipt.utc_day == reservation.utc_day
        assert entry.event_id == event["event_id"] == state.latest_event_id
        assert entry.settled_delta_usd == day.settled_usd == Decimal("0.0009")
        assert state.status == "settled" and state.reserved_usd == day.reserved_usd == 0
        recorded = (await db.scalars(select(LLMAttempt).filter_by(tenant_id=world.tenant))).one()
        assert recorded.attempt_key == attempt_key(
            tenant_id=world.tenant,
            purpose="analysis",
            stage="text_analysis",
            source_id=world.source,
            analysis_date=recorded.analysis_date,
            job_id=job.id,
            agent_task_id=None,
            model_id=receipt.model_id,
            prompt_tokens=None,
            completion_tokens=None,
            dispatch_id=attempt.dispatch_id,
        )
        assert recorded.job_id == job.id and recorded.agent_task_id is None and recorded.source_id == world.source
        assert recorded.llm_model_row_id == receipt.llm_model_row_id and recorded.model_id == receipt.model_id
        assert recorded.cost_usd is None and recorded.cost_certainty == "undefined"
        assert recorded.outcome == "failed_transport"
    assert world.calls == ["post"] and await JobManager.claim_job(job.id) is None


async def test_successful_paid_response_has_one_job_bound_attempt(world, monkeypatch, caplog):
    class Transport:
        async def post(self, url, **kwargs):
            assert url == "https://t99-rehearsal.invalid/v1/chat/completions"
            world.calls.append("post")
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": '{"summary":"Synthetic accepted result"}'}}],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 1, "cost": "0.0009"},
                },
            )

    @asynccontextmanager
    async def transport():
        yield Transport()

    monkeypatch.setattr(llm_client, "provider_http_client", transport)
    async with async_session_maker() as db, db.begin():
        scenario = await db.get(AgentScenario, world.scenario)
        scenario.output_schema = {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
        }
    task, ref = await _plan(world)
    with world.scope():
        admitted = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="ah-ok")
    async with _park_empty_schedules():
        job = await JobManager.claim_job(admitted.job_id)
        outcome = await _execute_claimed(job)
        assert world.calls == ["post"] and outcome["status"] == "done"
        assert "task_staged_retirement_failed" not in caplog.text
    async with async_session_maker() as db:
        receipt, personal, _, state, day = await _rows(db, world, job.id)
        assert (await db.scalars(select(CollectedItem.id).filter_by(source_id=world.source))).one()
        journal = (await db.scalars(select(LLMAttempt).filter_by(tenant_id=world.tenant))).one()
        assert state.status == "settled" and day.reserved_usd == 0
        assert journal.cost_usd == day.settled_usd == Decimal("0.0009")
        assert journal.outcome == "succeeded"
        assert personal.payer_user_id == personal.initiated_by_user_id == world.user
        assert journal.job_id == receipt.job_id == job.id and journal.agent_task_id is None
        assert journal.source_id == world.source and journal.llm_model_row_id == receipt.llm_model_row_id
        assert journal.attempt_key == attempt_key(
            tenant_id=world.tenant,
            purpose="analysis",
            stage="text_analysis",
            source_id=world.source,
            analysis_date=journal.analysis_date,
            job_id=job.id,
            agent_task_id=None,
            model_id=receipt.model_id,
            prompt_tokens=8,
            completion_tokens=1,
            dispatch_id=receipt.dispatch_id,
        )


@pytest.mark.parametrize("lower_limit", [True, False])
async def test_locked_schedule_reservation_uses_current_payer_limit(world, lower_limit):
    from app.services.ai.budget_admission import BudgetAdmissionDenied
    from app.services.billing.payer import configure_current_personal_account, consent_current_user_as_task_payer
    from tests.shared.legacy_task_creation import create_legacy_schedule
    from tests.shared.maintenance_storage import observed_sql

    with world.scope():
        schedule = await create_legacy_schedule(name="Scheduled", cron_expr="@once", job_type="collect")
        await consent_current_user_as_task_payer(schedule.id)
        async with async_session_maker() as db:
            model = (
                await db.scalars(
                    select(LLMModel).filter_by(owner_user_id=world.user).options(selectinload(LLMModel.provider))
                )
            ).one()
            cached = await db.get(PersonalBillingAccount, world.account)
            assert cached.daily_limit_usd == 1
            if lower_limit:
                await configure_current_personal_account("0.000000001")
                assert cached.daily_limit_usd == 1
            reservation = PersonalLLMBudgetDay.objects.reserve_dispatch(
                model,
                purpose="analysis",
                stage="text_analysis",
                execution={"agent_task_id": schedule.id, "initiated_by_user_id": world.user},
                request_shape=dict(
                    adapter="openai_chat_completions",
                    provider_name=model.provider.name,
                    model_id=model.model_id,
                    has_media=False,
                    uses_tools=False,
                    requested_output_tokens=16,
                ),
                session=db,
            )
            if lower_limit:
                with pytest.raises(BudgetAdmissionDenied, match="daily limit"):
                    await reservation
                assert await db.scalar(select(PersonalLLMReservation.id).filter_by(account_id=world.account)) is None
                assert await db.scalar(select(LLMDispatchReceipt.id).filter_by(tenant_id=world.tenant)) is None
            else:
                with observed_sql() as statements:
                    await reservation
                reads = [q for q in statements if f"FROM {DRILL}.agent_tasks " in q]
                assert len(reads) == 1 and reads[0].startswith(f"SELECT {DRILL}.agent_tasks.id ")
                assert "FOR UPDATE" in reads[0]
                consent = next(q for q in statements if "task_billing_payers" in q and "FOR UPDATE" in q)
                assert statements.index(reads[0]) < statements.index(consent)
                assert await db.scalar(select(PersonalLLMReservation.id).filter_by(account_id=world.account))
    assert not world.calls
