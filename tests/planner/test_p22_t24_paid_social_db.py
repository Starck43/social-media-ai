"""Canonical paid social analysis and digest through real worker and ledger transactions."""

import json
import os
from contextlib import contextmanager
from datetime import datetime, time, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, update

from app.api.v2 import tasks as api
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _execute_claimed
from app.models import (
    AgentScenario,
    CollectedItem,
    DigestRun,
    LLMCatalog,
    LLMModel,
    LLMProvider,
    PersonalBillingAccount,
    PlatformRole,
    Tenant,
    TenantUser,
    User,
    WorkspaceRole,
)
from app.models.billing.dispatch import PersonalLLMDispatch
from app.models.billing.ledger import (
    PersonalBillingCutover,
    PersonalLLMBoundPolicy,
    PersonalLLMLedgerEntry,
)
from app.models.managers.job_manager import JobManager
from app.schemas.work_tasks import PlanDraft, PlanPublication, WorkTaskCreate
from app.services.ai import llm_client
from app.utils.crypto import encrypt_secret
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

ANALYSIS_PROMPT = "Pinned transit analysis"
DIGEST_PROMPT = "Pinned transit digest"
POST_TEXT = "The city opened a new bus route connecting the central station to the university."
ANALYSIS_SUMMARY = "A new bus route connects the station and university."
DIGEST_SUMMARY = "The new bus route connects two major destinations."


@pytest.fixture
async def workspace(monkeypatch):
    # Billing evidence is append-only. Run on an owned disposable cluster so
    # neither fixture teardown nor normal application code can delete receipts.
    if os.environ.get("T24_DISPOSABLE_POSTGRES") != "1":
        pytest.skip("requires the T24 disposable PostgreSQL cluster")
    assert require_isolated_schema() == "test_p22_t24_candidate"
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    tag = f"t24-paid-{uuid4().hex}"
    async with async_session_maker() as session, session.begin():
        admin = await session.scalar(select(PlatformRole.id).where(PlatformRole.codename == "admin"))
        owner = await session.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "owner"))
        user = User(username=tag, email=f"{tag}@example.invalid", hashed_password="synthetic", role_id=admin)
        session.add(user)
        await session.flush()
        tenants = [Tenant(name=f"{tag}-{i}", slug=f"{tag}-{i}", plan_holder_user_id=user.id) for i in range(2)]
        session.add_all(tenants)
        await session.flush()
        session.add_all(
            TenantUser(
                tenant_id=tenant.id, user_id=user.id, role_id=owner, channel="web", external_user_id=str(user.id)
            )
            for tenant in tenants
        )

    @contextmanager
    def scope():
        with tenant_scope(tenants[0].id), permission_scope(user, member_grants=workspace_grants("owner")):
            yield

    return SimpleNamespace(tenants=tenants, user=user, scope=scope)


async def _prepare_paid_social(workspace, source_id):
    now = datetime.now(timezone.utc)
    user_id = workspace.user.id
    tenant_id = workspace.tenants[0].id
    async with async_session_maker() as session, session.begin():
        account = PersonalBillingAccount(
            user_id=user_id,
            daily_limit_usd=Decimal("1"),
            is_active=True,
            configured_at=now,
            policy_version="personal-daily-cap-v1",
        )
        catalog = LLMCatalog(kind="personal", owner_user_id=user_id, is_active=True)
        session.add_all([account, catalog])
        await session.flush()
        provider = LLMProvider(
            catalog_id=catalog.id,
            owner_user_id=user_id,
            uid=f"t24-social-{user_id}",
            name=f"t24-social-{user_id}",
            api_format="openai",
            base_url="https://t24-provider.example.invalid/v1",
            encrypted_api_key=encrypt_secret("synthetic-t24-key"),
            is_active=True,
        )
        session.add(provider)
        await session.flush()
        model = LLMModel(
            provider_id=provider.id,
            catalog_id=catalog.id,
            owner_user_id=user_id,
            name="T24 synthetic model",
            model_id="t24-social",
            model_type="text",
            input_cost_per_1k=Decimal("0.01"),
            output_cost_per_1k=Decimal("0.02"),
            cache_read_cost_per_1m=0,
            cache_write_5m_cost_per_1m=0,
            cache_write_1h_cost_per_1m=0,
            pricing_token_unit=1_000,
            max_tokens=128,
            default_temperature=0.0,
            is_active=True,
        )
        session.add(model)
        await session.flush()
        scenario = AgentScenario(
            tenant_id=tenant_id,
            name="Transit scenario",
            base_prompt=ANALYSIS_PROMPT + "\n{text}",
            summary_prompt=DIGEST_PROMPT,
            text_llm_model_id=model.id,
            max_tokens=128,
            output_schema={
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
                "additionalProperties": False,
            },
        )
        session.add_all(
            [
                PersonalBillingCutover(
                    account_id=account.id,
                    effective_at=datetime.combine(now.date(), time.min, timezone.utc),
                    reviewed_by_user_id=user_id,
                    review_version="t24-test-v1",
                ),
                PersonalLLMBoundPolicy(
                    provider_row_id=provider.id,
                    model_row_id=model.id,
                    provider_name=provider.name,
                    model_id=model.model_id,
                    version="t24-test-v1",
                    max_input_tokens=8_192,
                    max_output_tokens=128,
                    request_mode="text_only",
                    reviewed_by_user_id=user_id,
                ),
                CollectedItem(
                    tenant_id=tenant_id,
                    source_id=source_id,
                    content_hash="synthetic-transit",
                    external_id="synthetic-transit",
                    platform="vk",
                    text=POST_TEXT,
                    published_at=now,
                    media_type="text",
                ),
                scenario,
            ]
        )
        await session.flush()
        return account.id, scenario.id


@pytest.mark.parametrize("revoke_payer", [False, True])
async def test_paid_social_uses_pinned_prompts_and_settles_once(workspace, vk_sources, monkeypatch, revoke_payer):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "LLM_REQUEST_DELAY", 0)
    source_id = vk_sources[0]
    account_id, scenario_id = await _prepare_paid_social(workspace, source_id)
    received = []

    def respond(request):
        assert str(request.url) == "https://t24-provider.example.invalid/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer synthetic-t24-key"
        payload = json.loads(request.content)
        assert payload["model"] == "t24-social"
        prompt = "\n".join(message["content"] for message in payload["messages"])
        received.append(prompt)
        if len(received) == 1:
            assert ANALYSIS_PROMPT in prompt and POST_TEXT in prompt
            summary = ANALYSIS_SUMMARY
        else:
            assert len(received) == 2
            assert DIGEST_PROMPT in prompt and ANALYSIS_SUMMARY in prompt
            summary = DIGEST_SUMMARY
        assert "Edited after publication" not in prompt
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps({"summary": summary})}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 20,
                    "completion_tokens": 10,
                    "total_tokens": 30,
                    "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                },
            },
        )

    monkeypatch.setattr(
        llm_client,
        "provider_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )

    plan = {
        "bindings": [
            {"name": "vk", "capability": "vk.posts.read", "resource_id": source_id, "vk_access": {"mode": "api"}}
        ],
        "steps": [
            {"name": "cached", "operation": "social.cached", "bindings": ["vk"]},
            {
                "name": "analyze",
                "operation": "social.analyze",
                "inputs": {"posts": ["cached"]},
                "scenario_id": scenario_id,
            },
            {
                "name": "digest",
                "operation": "social.digest",
                "inputs": {"analysis": ["analyze"]},
                "scenario_id": scenario_id,
            },
        ],
        "pay_with_own_account": True,
    }
    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Paid transit report"))
        assert (await api.preview_plan(PlanDraft(plan=plan), task.id))["runnable"]
        published = await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        assert published.task_id == task.id

    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(AgentScenario)
            .where(AgentScenario.id == scenario_id)
            .values(base_prompt="Edited after publication", summary_prompt="Edited after publication")
        )

    with workspace.scope():
        admitted = await api.run_task(task.id, "t24-transit-report")
        assert admitted.revision == published.revision
    if revoke_payer:
        async with async_session_maker() as session, session.begin():
            await session.execute(
                update(PersonalBillingAccount).where(PersonalBillingAccount.id == account_id).values(is_active=False)
            )

    job = await JobManager.claim_job(admitted.job_id)
    assert job is not None
    outcome = await _execute_claimed(job)
    with workspace.scope():
        replay = await api.run_task(task.id, "t24-transit-report")
        assert replay.replayed and replay.run_id == admitted.run_id
        results = await api.run_results(admitted.run_id)

    async with async_session_maker() as session:
        dispatches = list(
            await session.scalars(select(PersonalLLMDispatch).where(PersonalLLMDispatch.job_id == admitted.job_id))
        )
        if revoke_payer:
            assert outcome["status"] == "failed"
            assert not received and not dispatches
            assert results["items"] == []
            return

        assert outcome["status"] == "done"
        assert len(received) == len(dispatches) == 2
        assert {row.stage for row in dispatches} == {"text_analysis", "digest_summary"}
        assert {row.payer_user_id for row in dispatches} == {workspace.user.id}
        assert {row.account_id for row in dispatches} == {account_id}
        settlements = list(
            await session.scalars(
                select(PersonalLLMLedgerEntry).where(
                    PersonalLLMLedgerEntry.dispatch_id.in_([row.dispatch_id for row in dispatches]),
                    PersonalLLMLedgerEntry.entry_kind == "settlement",
                )
            )
        )
        assert len(settlements) == 2 and all(row.settled_delta_usd == Decimal("0.0004") for row in settlements)
        assert {item["kind"] for item in results["items"]} >= {"analysis", "digest"}
        (digest_item,) = [item for item in results["items"] if item["kind"] == "digest"]
        digest = await session.get(DigestRun, digest_item["id"])
        assert digest.content == DIGEST_SUMMARY
