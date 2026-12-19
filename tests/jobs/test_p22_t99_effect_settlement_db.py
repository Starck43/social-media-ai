"""Ordinary personal USD accounting; one private synthetic paid canonical run."""

import asyncio
import json
import os
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import datetime, time, timezone
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, text

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _execute_claimed
from app.models import (
    AgentScenario,
    CollectedItem,
    Job,
    LLMCatalog,
    LLMDispatchReceipt,
    LLMModel,
    LLMOutcomeEvent,
    LLMProvider,
    LLMTokenAllowanceReservation,
    Platform,
    PlatformRole,
    Source,
    Tenant,
    TenantUser,
    User,
    WorkspaceRole,
)
from app.models.billing.billing import PersonalBillingAccount
from app.models.billing.dispatch import PersonalLLMDispatch
from app.models.billing.ledger import (
    PersonalBillingCutover,
    PersonalLLMBoundPolicy,
    PersonalLLMBudgetDay,
    PersonalLLMLedgerEntry,
    PersonalLLMReservation,
    PersonalLLMReservationState,
)
from app.models.managers.job_manager import JobManager
from app.models.managers.personal_llm_billing_manager import PersonalDispatchConflict
from app.models.planner import TaskRun
from app.services.ai import llm_client
from app.services.ai.dispatch_receipts import RECEIPT_FIELDS
from app.services.ai.outcome_events import build_outcome_event
from app.services.billing.personal_ledger import observe_personal_outcome
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.monitoring.collector import ContentCollector
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from app.types import PlatformType, SourceType
from app.utils.crypto import encrypt_secret
from scripts.p22_t99_paid_analysis import AnalysisAttempt, reconcile_analysis
from tests.support.schema_guard import require_isolated_schema

DRILL = "t99_settlement_drill"
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def world(monkeypatch):
    if os.getenv("P22_T99_SETTLEMENT_DRILL") != "1" or require_isolated_schema() != DRILL:
        pytest.skip("Requires an explicitly disposable T99.C.1 database")
    async with async_session_maker() as session:
        assert await session.scalar(
            text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''")
        )
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    monkeypatch.setattr(settings, "LLM_DISPATCH_SEAM_ENABLED", False)
    monkeypatch.setattr(settings, "LLM_REQUEST_DELAY", 0)
    methods = ["wall.get", "groups.getById", "users.get"]
    monkeypatch.setattr(settings, "VK_SERVICE_KEY", "synthetic-service-fixture")
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_GRANTS", methods)
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_SCOPES", {method: [] for method in methods})

    observed = []
    calls = []
    attempts = []

    async def refuse_collection(*args, **kwargs):
        pytest.fail("Cached accounting must not collect from a provider")

    monkeypatch.setattr(ContentCollector, "collect_from_source", refuse_collection)

    class Transport:
        async def post(self, url, **kwargs):
            calls.append("post")
            assert url == "https://t99-rehearsal.invalid/v1/chat/completions"
            assert not observed, "No additional simulated transport is permitted"
            # Pin the sole committed dispatch before losing the response.
            async with async_session_maker() as session:
                dispatch = (await session.scalars(select(PersonalLLMDispatch).filter_by(tenant_id=tenant.id))).one()
                run = (
                    await session.scalars(select(TaskRun).filter_by(tenant_id=tenant.id, job_id=dispatch.job_id))
                ).one()
                assert run.status == "running"
                attempts.append(
                    AnalysisAttempt(
                        tenant.id,
                        run.task_id,
                        run.revision,
                        run.id,
                        dispatch.job_id,
                        dispatch.payer_user_id,
                        dispatch.account_id,
                        dispatch.dispatch_id,
                    )
                )
            # The simulator owns this final evidence; its first response is lost.
            observed.append(
                {
                    "accounting_usage": {"prompt_tokens": 8, "completion_tokens": 1},
                    "accounting_cost_reported": True,
                    "accounting_cost_usd": "0.0009",
                }
            )
            raise httpx.TimeoutException("synthetic response lost")

    @asynccontextmanager
    async def fixture_transport():
        yield Transport()

    monkeypatch.setattr(llm_client, "provider_http_client", fixture_transport)

    key, now = f"t99-c1-{uuid4().hex}", datetime.now(timezone.utc)
    async with async_session_maker() as session, session.begin():
        role_id = await session.scalar(select(PlatformRole.id).where(PlatformRole.codename == "user"))
        reviewer_role_id = (
            await session.scalars(select(PlatformRole.id).where(PlatformRole.codename == "admin"))
        ).one()
        owner_id = await session.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "owner"))
        user = User(
            username=key, email=f"{key}@example.invalid", hashed_password="synthetic", role_id=role_id, is_active=True
        )
        # Mirror the reviewed guard fixtures: the payer remains an ordinary
        # member. This separate synthetic reviewer has no workspace membership,
        # account, catalog or execution context, and signs only setup records.
        reviewer = User(
            username=f"{key}-reviewer",
            email=f"{key}-reviewer@example.invalid",
            hashed_password="synthetic-not-a-login",
            role_id=reviewer_role_id,
            is_active=True,
        )
        session.add_all([user, reviewer])
        await session.flush()
        tenant = Tenant(name=key, slug=key, plan="pro", plan_holder_user_id=user.id)
        account = PersonalBillingAccount(
            user_id=user.id,
            daily_limit_usd=Decimal("1"),
            is_active=True,
            configured_at=now,
            policy_version="personal-daily-cap-v1",
        )
        catalog = LLMCatalog(kind="personal", owner_user_id=user.id, is_active=True)
        session.add_all([tenant, account, catalog])
        await session.flush()
        provider = LLMProvider(
            uid=key,
            name=key,
            catalog_id=catalog.id,
            owner_user_id=user.id,
            base_url="https://t99-rehearsal.invalid/v1",
            api_format="openai",
            encrypted_api_key=encrypt_secret("synthetic-never-transmitted"),
            is_active=True,
        )
        session.add_all(
            [
                provider,
                TenantUser(
                    tenant_id=tenant.id,
                    user_id=user.id,
                    channel="web",
                    external_user_id=str(user.id),
                    role_id=owner_id,
                    is_active=True,
                ),
                PersonalBillingCutover(
                    account_id=account.id,
                    effective_at=datetime.combine(now.date(), time.min, timezone.utc),
                    reviewed_by_user_id=reviewer.id,
                    review_version="synthetic-t99-only",
                ),
            ]
        )
        await session.flush()
        model = LLMModel(
            provider_id=provider.id,
            catalog_id=catalog.id,
            owner_user_id=user.id,
            model_id=key,
            name=key,
            model_type="text",
            input_cost_per_1k=Decimal("0.1"),
            output_cost_per_1k=Decimal("0.1"),
            cache_read_cost_per_1m=0,
            cache_write_5m_cost_per_1m=0,
            cache_write_1h_cost_per_1m=0,
            pricing_token_unit=1000,
            max_tokens=64,
            max_output_tokens=16,
            context_window_tokens=4096,
            default_temperature=0,
            is_active=True,
        )
        platform_id = await session.scalar(select(Platform.id).where(Platform.platform_type == PlatformType.VK))
        source = Source(
            tenant_id=tenant.id,
            platform_id=platform_id,
            name="Synthetic source",
            external_id="101",
            source_type=SourceType.GROUP,
            params={},
            is_active=True,
        )
        session.add_all([model, source])
        await session.flush()
        scenario = AgentScenario(
            tenant_id=tenant.id,
            name="Synthetic text scenario",
            base_prompt="Test only",
            text_llm_model_id=model.id,
            max_tokens=16,
            content_types=["text"],
            is_active=True,
        )
        session.add_all(
            [
                scenario,
                PersonalLLMBoundPolicy(
                    provider_row_id=provider.id,
                    model_row_id=model.id,
                    provider_name=provider.name,
                    model_id=model.model_id,
                    version="synthetic-t99-v1",
                    max_input_tokens=1024,
                    max_output_tokens=16,
                    request_mode="text_only",
                    reviewed_by_user_id=reviewer.id,
                ),
                CollectedItem(
                    tenant_id=tenant.id,
                    source_id=source.id,
                    platform="vk",
                    text="Synthetic content only",
                    content_hash=sha256(key.encode()).hexdigest(),
                ),
            ]
        )
        await session.flush()

    @contextmanager
    def scope():
        with tenant_scope(tenant.id), permission_scope(user, member_grants=workspace_grants("owner")):
            yield

    # Keep immutable rows as evidence until this dedicated cluster is destroyed.
    return SimpleNamespace(
        tenant=tenant.id,
        user=user.id,
        account=account.id,
        source=source.id,
        scenario=scenario.id,
        scope=scope,
        observed=observed,
        calls=calls,
        attempts=attempts,
    )


async def _plan(world, *, consent=True):
    raw = {
        "pay_with_own_account": consent,
        "bindings": [
            {"name": "cache", "resource_id": world.source, "capability": "vk.posts.read", "vk_access": {"mode": "api"}}
        ],
        "steps": [
            {"name": "read", "operation": "social.cached", "bindings": ["cache"], "max_items": 1},
            {
                "name": "analyze",
                "operation": "social.analyze",
                "inputs": {"posts": ["read"]},
                "scenario_id": world.scenario,
            },
        ],
    }
    with world.scope():
        task = await task_service.create(CreateTask(title="Synthetic canonical accounting"))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(raw))
    return task, ref


async def _rows(session, world, job_id):
    receipt = (
        await session.scalars(
            select(LLMDispatchReceipt).where(
                LLMDispatchReceipt.tenant_id == world.tenant, LLMDispatchReceipt.job_id == job_id
            )
        )
    ).one()
    personal = (
        await session.scalars(
            select(PersonalLLMDispatch).where(
                PersonalLLMDispatch.tenant_id == world.tenant, PersonalLLMDispatch.job_id == job_id
            )
        )
    ).one()
    own = dict(dispatch_id=receipt.dispatch_id, account_id=world.account, utc_day=receipt.utc_day)
    reservation = (await session.scalars(select(PersonalLLMReservation).filter_by(**own))).one()
    state = (await session.scalars(select(PersonalLLMReservationState).filter_by(**own))).one()
    day = (
        await session.scalars(select(PersonalLLMBudgetDay).filter_by(account_id=world.account, utc_day=receipt.utc_day))
    ).one()
    return receipt, personal, reservation, state, day


async def _pending_response(world):
    task, ref = await _plan(world)
    with world.scope():
        admitted = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="test")
    job = await JobManager.claim_job(admitted.job_id)
    assert job is not None
    outcome = await _execute_claimed(job)
    assert len(world.observed) == len(world.calls) == 1, outcome
    async with async_session_maker() as session:
        receipt, personal, reservation, state, day = await _rows(session, world, job.id)
        run = await session.get(TaskRun, admitted.run_id)
        assert (run.task_id, run.revision, run.job_id, run.payer_user_id) == (task.id, ref.revision, job.id, world.user)
        assert receipt.agent_task_id is None and receipt.source_id == world.source
        assert (personal.dispatch_id, personal.account_id, personal.payer_user_id, personal.initiated_by_user_id) == (
            receipt.dispatch_id,
            world.account,
            world.user,
            world.user,
        )
        assert state.status == "reserved" and state.settled_usd == day.settled_usd == 0
        assert reservation.ceiling_usd == state.reserved_usd == day.reserved_usd > Decimal("0.0009")
        [prior] = (await session.scalars(select(LLMOutcomeEvent).filter_by(dispatch_id=receipt.dispatch_id))).all()
        assert state.latest_event_id == prior.event_id and prior.outcome == "unknown"
        assert prior.dispatch_state == "possible" and prior.cost_usd is None
        assert await session.get(Job, job.id) is not None
        assert not (
            await session.scalars(select(LLMTokenAllowanceReservation).filter_by(dispatch_id=receipt.dispatch_id))
        ).all()
        record = {name: getattr(receipt, name) for name in RECEIPT_FIELDS}

    event = build_outcome_event(
        record,
        event_id=uuid4().hex,
        observed_at=datetime.now(timezone.utc),
        event_kind="reconciliation",
        dispatch_state="response_received",
        outcome="succeeded",
        accounting_envelope=world.observed[0],
    )
    with world.scope():
        with pytest.raises(PersonalDispatchConflict, match="Stored outcome event is unavailable"):
            await observe_personal_outcome(tenant_id=world.tenant, event_id=event["event_id"])
    async with async_session_maker() as session:
        _, _, _, pending, held = await _rows(session, world, job.id)
        assert pending.latest_event_id == prior.event_id and pending.status == "reserved"
        assert held.reserved_usd == reservation.ceiling_usd and held.settled_usd == 0

    with world.scope():
        assert await LLMOutcomeEvent.objects.record_event(event) is True
        assert await LLMOutcomeEvent.objects.record_event(event) is False

        (attempt,) = world.attempts
        assert attempt == AnalysisAttempt(
            world.tenant, task.id, ref.revision, admitted.run_id, job.id, world.user, world.account, receipt.dispatch_id
        )
    return task, ref, admitted, job, attempt, event, reservation


async def test_conflicting_stored_responses_hold_original_reservation(world):
    _, _, _, job, attempt, first, reservation = await _pending_response(world)
    async with async_session_maker() as session:
        receipt, *_ = await _rows(session, world, job.id)
        record = {name: getattr(receipt, name) for name in RECEIPT_FIELDS}
    second = build_outcome_event(
        record,
        event_id=uuid4().hex,
        observed_at=datetime.now(timezone.utc),
        event_kind="reconciliation",
        dispatch_state="response_received",
        outcome="succeeded",
        accounting_envelope={**world.observed[0], "accounting_cost_usd": "0.0011"},
    )
    with world.scope():
        assert await LLMOutcomeEvent.objects.record_event(second)
        for event in (first, second):
            with pytest.raises(PermissionError, match="analysis_reconciliation_unavailable"):
                await reconcile_analysis(attempt, event_id=event["event_id"])
    async with async_session_maker() as session:
        _, _, _, state, day = await _rows(session, world, job.id)
        assert state.status == "reserved" and day.reserved_usd == reservation.ceiling_usd
        assert day.settled_usd == 0 and len(world.calls) == 1
        assert not await session.scalar(
            select(PersonalLLMLedgerEntry).filter_by(dispatch_id=attempt.dispatch_id, entry_kind="settlement")
        )


@pytest.mark.parametrize("guarded", [False, True], ids=["ordinary", "current-authority"])
async def test_canonical_unknown_and_exact_late_personal_observation_settle_original_day_once(world, guarded):
    task, ref, admitted, job, attempt, event, reservation = await _pending_response(world)
    with world.scope():
        if guarded:
            await _deny_inexact_or_revoked(world, attempt, event["event_id"])

        async def observe():
            if guarded:
                return await reconcile_analysis(attempt, event_id=event["event_id"])
            return await observe_personal_outcome(tenant_id=world.tenant, event_id=event["event_id"])

        assert sorted(await asyncio.gather(observe(), observe())) == [False, True]
        assert await observe() is False
        replay = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="test")
        assert replay.replayed and (replay.run_id, replay.job_id) == (admitted.run_id, job.id)
    assert len(world.observed) == len(world.calls) == 1 and await JobManager.claim_job(job.id) is None
    async with async_session_maker() as session:
        receipt, personal, reservation, state, day = await _rows(session, world, job.id)
        assert personal.payer_user_id == world.user and state.latest_event_id == event["event_id"]
        assert state.status == "settled" and state.reserved_usd == day.reserved_usd == 0
        assert state.settled_usd == day.settled_usd == Decimal("0.0009")
        [entry] = (
            await session.scalars(
                select(PersonalLLMLedgerEntry).filter_by(dispatch_id=receipt.dispatch_id, entry_kind="settlement")
            )
        ).all()
        assert (entry.account_id, entry.utc_day, entry.event_id) == (world.account, receipt.utc_day, event["event_id"])
        assert entry.reserved_delta_usd == -reservation.ceiling_usd and entry.settled_delta_usd == Decimal("0.0009")
        assert (
            len((await session.scalars(select(LLMOutcomeEvent).filter_by(dispatch_id=receipt.dispatch_id))).all()) == 2
        )


@pytest.mark.parametrize("reason", ["no_consent", "inactive_account"])
async def test_canonical_admission_without_current_personal_consent_does_not_dispatch(world, reason):
    task, ref = await _plan(world, consent=reason != "no_consent")
    if reason == "inactive_account":
        async with async_session_maker() as session, session.begin():
            account = await session.get(PersonalBillingAccount, world.account)
            account.is_active = False
    error = TaskRunAdmissionError if reason == "no_consent" else ExecutionPlanError
    with world.scope(), pytest.raises(error, match="payer_unavailable"):
        await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="denied")
    assert world.observed == world.calls == []
    async with async_session_maker() as session:
        assert not (await session.scalars(select(TaskRun).filter_by(task_id=task.id))).all()
        assert not (await session.scalars(select(PersonalLLMDispatch).filter_by(tenant_id=world.tenant))).all()


async def _deny_inexact_or_revoked(world, attempt, event_id):
    for name in ("tenant_id", "revision", "run_id", "job_id", "payer_id", "account_id", "dispatch_id"):
        value = uuid4().hex if name == "dispatch_id" else getattr(attempt, name) + 1
        with pytest.raises(PermissionError, match="analysis_reconciliation_unavailable"):
            await reconcile_analysis(replace(attempt, **{name: value}), event_id=event_id)
    with pytest.raises(PermissionError, match="analysis_reconciliation_unavailable"):
        await reconcile_analysis(attempt, event_id=uuid4().hex)

    for model, filters, reason in (
        (TenantUser, dict(tenant_id=world.tenant, user_id=world.user), "planner_denied"),
        (PersonalBillingAccount, dict(id=world.account), "payer_unavailable"),
        (Source, dict(id=world.source), "resource_unavailable"),
    ):
        async with async_session_maker() as session, session.begin():
            row = (await session.scalars(select(model).filter_by(**filters))).one()
            row.is_active = False
        with pytest.raises((PermissionError, ExecutionPlanError), match=reason):
            await reconcile_analysis(attempt, event_id=event_id)
        async with async_session_maker() as session, session.begin():
            row = (await session.scalars(select(model).filter_by(**filters))).one()
            row.is_active = True
            _, _, reservation, state, day = await _rows(session, world, attempt.job_id)
            assert state.status == "reserved" and day.reserved_usd == reservation.ceiling_usd
            assert day.settled_usd == 0 and not await session.scalar(
                select(PersonalLLMLedgerEntry).filter_by(event_id=event_id)
            )
