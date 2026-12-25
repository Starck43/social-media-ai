"""Personal digest accounting on a disposable T99 cluster, with no delivery."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.jobs.dispatcher import _execute_claimed
from app.models import AgentScenario, DigestRun, LLMAttempt, LLMDispatchReceipt, LLMOutcomeEvent, PersonalLLMDispatch
from app.models.billing.ledger import PersonalLLMBudgetDay, PersonalLLMLedgerEntry, PersonalLLMReservationState
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun
from app.services.ai import llm_client
from app.services.ai.attempt_journal import PURPOSE_DIGEST, STAGE_DIGEST_SUMMARY, attempt_key
from app.services.ai.dispatch_receipts import RECEIPT_FIELDS
from app.services.ai.outcome_events import build_outcome_event
from app.services.billing.personal_ledger import observe_personal_outcome
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from tests.jobs.test_p22_t101_paid_worker import _park_empty_schedules

pytest_plugins = ("tests.jobs.test_p22_t99_effect_settlement_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

ANALYSIS = Decimal("0.0009")
DIGEST = Decimal("0.0011")


async def _admit(world):
    async with async_session_maker() as db, db.begin():
        scenario = await db.get(AgentScenario, world.scenario)
        scenario.output_schema = {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
        }
    plan = {
        "pay_with_own_account": True,
        "bindings": [
            {"name": "cache", "capability": "vk.posts.read", "resource_id": world.source, "vk_access": {"mode": "api"}}
        ],
        "steps": [
            {"name": "read", "operation": "social.cached", "bindings": ["cache"], "max_items": 1},
            {
                "name": "analyze",
                "operation": "social.analyze",
                "inputs": {"posts": ["read"]},
                "scenario_id": world.scenario,
            },
            {
                "name": "digest",
                "operation": "social.digest",
                "inputs": {"analysis": ["analyze"]},
                "scenario_id": world.scenario,
            },
        ],
    }
    with world.scope():
        task = await task_service.create(CreateTask(title="Synthetic web digest"))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(plan))
        return await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="aj")


async def _state(db, dispatch_id):
    return (await db.scalars(select(PersonalLLMReservationState).filter_by(dispatch_id=dispatch_id))).one()


@pytest.mark.parametrize("lost", [False, True])
async def test_digest_accounting_survives_reversal(world, monkeypatch, lost):
    class Transport:
        async def post(self, url, **kwargs):
            assert url == "https://t99-rehearsal.invalid/v1/chat/completions"
            world.calls.append("post")
            digest = len(world.calls) == 2
            if digest and lost:
                raise httpx.TimeoutException("synthetic digest response lost")
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": '{"summary":"Synthetic result"}'}}],
                    "usage": {
                        "prompt_tokens": 10 if digest else 8,
                        "completion_tokens": 1,
                        "cost": str(DIGEST if digest else ANALYSIS),
                    },
                },
            )

    @asynccontextmanager
    async def transport():
        yield Transport()

    monkeypatch.setattr(llm_client, "provider_http_client", transport)
    admitted = await _admit(world)
    async with _park_empty_schedules():
        with world.scope():
            assert await JobManager().source_activity(world.source) == {"collect": False, "analyze": True}
        job = await JobManager.claim_job(admitted.job_id)
        outcome = await _execute_claimed(job)
        async with async_session_maker() as db:
            run = await db.get(TaskRun, admitted.run_id)
            assert world.calls == ["post", "post"], (outcome, run.result)
            assert run.job_id == job.id and run.payer_user_id == run.principal_id == world.user
            assert run.result["coverage"] == ("partial" if lost else "complete"), run.result
            receipts = (
                await db.scalars(select(LLMDispatchReceipt).filter_by(tenant_id=world.tenant, job_id=job.id))
            ).all()
            assert len(receipts) == 2 and len({r.dispatch_id for r in receipts}) == 2
            (receipt,) = [r for r in receipts if r.stage == STAGE_DIGEST_SUMMARY]
            assert receipt.agent_task_id is receipt.source_id is None
            personal = (await db.scalars(select(PersonalLLMDispatch).filter_by(dispatch_id=receipt.dispatch_id))).one()
            assert personal.account_id == world.account and personal.job_id == job.id
            assert personal.initiated_by_user_id == personal.payer_user_id == world.user
            state = await _state(db, receipt.dispatch_id)
            assert state.status == ("reserved" if lost else "settled")
            if lost:
                assert state.reserved_usd > DIGEST and state.settled_usd == 0
                prior = (await db.scalars(select(LLMOutcomeEvent).filter_by(dispatch_id=receipt.dispatch_id))).one()
                assert prior.event_id == state.latest_event_id and prior.outcome == "unknown" and prior.cost_usd is None
            rows = (await db.scalars(select(DigestRun).filter_by(tenant_id=world.tenant))).all()
            if lost:
                assert not rows
            else:
                (digest,) = rows
                assert (digest.status, digest.channel, digest.agent_task_id, digest.message_id) == (
                    "built",
                    "web",
                    None,
                    None,
                )
                assert Decimal(str(digest.llm_cost)) == DIGEST
            evidence = {field: getattr(receipt, field) for field in RECEIPT_FIELDS}

    with world.scope():
        if lost:
            event = build_outcome_event(
                evidence,
                event_id=uuid4().hex,
                observed_at=datetime.now(timezone.utc),
                event_kind="reconciliation",
                dispatch_state="response_received",
                outcome="succeeded",
                accounting_envelope={
                    "accounting_usage": {"prompt_tokens": 10, "completion_tokens": 1},
                    "accounting_cost_reported": True,
                    "accounting_cost_usd": str(DIGEST),
                },
            )
            assert await LLMOutcomeEvent.objects.record_event(event)
            results = await asyncio.gather(
                *(observe_personal_outcome(tenant_id=world.tenant, event_id=event["event_id"]) for _ in range(2))
            )
            assert sorted(results) == [False, True]
        replay = await task_run_service.admit_manual(run.task_id, expected_revision=run.revision, request_key="aj")
        assert replay.replayed and replay.run_id == run.id and replay.job_id == job.id
    assert await JobManager.claim_job(job.id) is None and world.calls == ["post", "post"]
    async with async_session_maker() as db:
        state = await _state(db, receipt.dispatch_id)
        assert state.status == "settled" and state.reserved_usd == 0 and state.settled_usd == DIGEST
        entry = (
            await db.scalars(
                select(PersonalLLMLedgerEntry).filter_by(dispatch_id=receipt.dispatch_id, entry_kind="settlement")
            )
        ).one()
        assert entry.account_id == world.account and entry.event_id == state.latest_event_id
        assert entry.utc_day == receipt.utc_day and entry.settled_delta_usd == DIGEST
        if lost:
            assert entry.event_id == event["event_id"]
            assert await db.scalar(select(DigestRun.id).filter_by(tenant_id=world.tenant)) is None
        day = (await db.scalars(select(PersonalLLMBudgetDay).filter_by(account_id=world.account))).one()
        assert day.settled_usd == ANALYSIS + DIGEST and day.reserved_usd == 0
        attempts = (await db.scalars(select(LLMAttempt).filter_by(tenant_id=world.tenant))).all()
        assert len(attempts) == 2 and {row.job_id for row in attempts} == {job.id}
        (analysis,) = [row for row in attempts if row.stage == "text_analysis"]
        assert analysis.source_id == world.source and analysis.cost_usd == ANALYSIS
        (journal,) = [row for row in attempts if row.stage == STAGE_DIGEST_SUMMARY]
        assert journal.purpose == PURPOSE_DIGEST
        assert journal.outcome == ("failed_transport" if lost else "succeeded")
        assert journal.cost_usd == (None if lost else DIGEST)
        assert journal.agent_task_id is journal.source_id is None
        assert journal.llm_model_row_id == receipt.llm_model_row_id
        assert journal.attempt_key == attempt_key(
            tenant_id=world.tenant,
            purpose=PURPOSE_DIGEST,
            stage=STAGE_DIGEST_SUMMARY,
            source_id=None,
            analysis_date=None,
            job_id=job.id,
            agent_task_id=None,
            model_id=receipt.model_id,
            prompt_tokens=None if lost else 10,
            completion_tokens=None if lost else 1,
            dispatch_id=receipt.dispatch_id,
        )
