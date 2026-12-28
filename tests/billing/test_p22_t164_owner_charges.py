"""Real PostgreSQL reservations and settlement. Disposable cluster only, no transport."""

import asyncio
import os
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import insert, literal, select
from sqlalchemy.exc import IntegrityError

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.personal_catalog_context import catalog_execution_scope, current_catalog_owner_id
from app.core.tenant_context import tenant_scope
from app.jobs import progress
from app.jobs.claim_outcomes import JobClaim
from app.models import (
    AgentScenario,
    LLMBudgetDay,
    LLMCatalog,
    LLMDispatchLease,
    LLMDispatchReceipt,
    LLMModel,
    LLMProvider,
    LLMTokenAllowanceCycle,
    LLMTokenAllowanceReservation,
    PersonalBillingAccount,
    PersonalBillingCutover,
    PersonalLLMBoundPolicy,
    PersonalLLMBudgetDay,
    PersonalLLMDispatch,
    Platform,
    PlatformRole,
    Source,
    Tenant,
    TenantUser,
    User,
    WorkspaceRole,
)
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun, TaskTrigger
from app.models.tenancy.service_plan import ServicePlanPolicy, UserServicePlan
from app.services.ai.atomic_admission import PERSONAL_TOKEN_POOL, TOKEN_ALLOWANCE_POOL, AtomicLLMAdmissionService
from app.services.ai.budget_admission import BudgetAdmissionDenied
from app.services.ai.dispatch_seam import (
    DispatchAdmission,
    DispatchContext,
    DispatchDenial,
    DispatchRequest,
    _compat_context,
)
from app.services.ai.personal_dispatch import validate_unmetered_task_dispatch
from app.services.ai.settlement import LLMSettlementService
from app.services.execution_plan_contracts import Binding, map_social_plan
from app.services.planner.canonical_tasks import CreateTask, UpdateParticipation, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_query_edit import QueryEdit, edit_queries
from app.services.task_run_admission import task_run_service
from app.services.task_run_triggers import task_trigger_service
from app.services.task_run_worker import _authorize_step, _snapshot
from app.types import PlatformType, SourceType
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@contextmanager
def actor(user, tenant, role):
    with tenant_scope(tenant.id), permission_scope(user, member_grants=workspace_grants(role)):
        yield


async def accounts(personal, *, token_limit=64):
    """The two workspaces have different plans. Maria is a member of both."""
    now = datetime.now(timezone.utc)
    tag = "t164-" + uuid4().hex[:12]
    async with async_session_maker() as db, db.begin():
        role = await db.scalar(select(PlatformRole.id).where(PlatformRole.codename == "user"))
        manager = await db.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "manager"))
        owner_role = await db.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "owner"))
        users = [
            User(
                username=f"{tag}-{i}",
                email=f"{tag}-{i}@example.invalid",
                hashed_password="synthetic",
                role_id=role,
                is_active=True,
            )
            for i in (0, 1)
        ]
        reviewer = User(
            username=tag,
            email=f"{tag}@example.invalid",
            hashed_password="synthetic",
            role_id=await db.scalar(select(PlatformRole.id).where(PlatformRole.codename == "admin")),
            is_active=True,
        )
        db.add_all([*users, reviewer])
        await db.flush()
        platform = await db.scalar(select(Platform.id).where(Platform.platform_type == PlatformType.VK))
        cases = []
        for i, owner in enumerate(users):
            key = f"{tag}-{i}"
            tenant = Tenant(name=key, slug=key, plan_holder_user_id=owner.id, plan="pro", is_active=True)
            policy = ServicePlanPolicy(
                plan_code="pro",
                policy_version=owner.id + 900000,
                module_grants=["*"],
                daily_quotas={},
                resource_limits=Tenant.PLAN_LIMITS["pro"],
                token_policy_configured=True,
                token_unit="token",
                token_period="30d",
                token_limit=token_limit + i,
            )
            db.add_all([tenant, policy])
            await db.flush()
            db.add(
                UserServicePlan(user_id=owner.id, plan_code="pro", policy_version=policy.policy_version, is_active=True)
            )
            for member in users[i:]:
                db.add(
                    TenantUser(
                        tenant_id=tenant.id,
                        user_id=member.id,
                        channel="web",
                        external_user_id=str(member.id),
                        role_id=owner_role if member.id == owner.id else manager,
                        is_active=True,
                    )
                )
            catalog_owner = owner.id if personal else None
            catalog = await db.scalar(select(LLMCatalog).where(LLMCatalog.owner_user_id == catalog_owner))
            if not catalog:
                catalog = LLMCatalog(
                    kind="personal" if personal else "platform", owner_user_id=catalog_owner, is_active=True
                )
                db.add(catalog)
                await db.flush()
            provider = LLMProvider(
                name=key,
                uid=key,
                base_url="https://invalid.example/v1",
                api_format="openai",
                owner_user_id=catalog_owner,
                is_active=True,
                catalog_id=catalog.id,
            )
            db.add(provider)
            await db.flush()
            model = LLMModel(
                provider_id=provider.id,
                provider=provider,
                catalog_id=catalog.id,
                owner_user_id=catalog_owner,
                name=key,
                model_id=key,
                model_type="text",
                cache_read_cost_per_1m=0,
                cache_write_5m_cost_per_1m=0,
                cache_write_1h_cost_per_1m=0,
                input_cost_per_1k=0.1,
                output_cost_per_1k=0.2,
                pricing_token_unit=1000,
                max_tokens=64,
                context_window_tokens=64,
                max_output_tokens=1,
                is_active=True,
            )
            db.add(model)
            await db.flush()
            day = dict(
                utc_day=now.date(),
                settled_usd=Decimal(0),
                reserved_usd=Decimal(0),
                undefined_count=0,
                unbounded_count=0,
                frozen=False,
                baseline_version="synthetic-v1",
            )
            if personal:
                account = PersonalBillingAccount(
                    user_id=owner.id,
                    daily_limit_usd=Decimal("0.014") if not i else Decimal("1"),
                    is_active=True,
                    configured_at=now,
                    policy_version="personal-daily-cap-v1",
                )
                db.add(account)
                await db.flush()
                db.add_all(
                    [
                        PersonalBillingCutover(
                            account_id=account.id,
                            effective_at=datetime.combine(now.date(), time.min, timezone.utc),
                            reviewed_by_user_id=reviewer.id,
                            review_version="clean-midnight-v1",
                        ),
                        PersonalLLMBoundPolicy(
                            provider_row_id=provider.id,
                            model_row_id=model.id,
                            provider_name=provider.name,
                            model_id=model.model_id,
                            version="synthetic-v1",
                            max_input_tokens=63,
                            max_output_tokens=1,
                            request_mode="text_only",
                            reviewed_by_user_id=reviewer.id,
                        ),
                        PersonalLLMBudgetDay(account_id=account.id, unresolved_count=0, **day),
                    ]
                )
            else:
                db.add(LLMBudgetDay(tenant_id=tenant.id, **day))
            scenario = AgentScenario(
                tenant_id=tenant.id, name=key, base_prompt="Summarize synthetic data", text_llm_model_id=model.id
            )
            source = Source(
                tenant_id=tenant.id,
                platform_id=platform,
                owner_user_id=owner.id,
                name=key,
                external_id=str(1000 + owner.id),
                source_type=SourceType.GROUP,
                params={},
                is_active=True,
            )
            db.add_all([scenario, source])
            await db.flush()
            cases.append(
                SimpleNamespace(
                    tenant=tenant,
                    owner=owner,
                    maria=users[1],
                    outsider_id=reviewer.id,
                    role="manager" if not i else "owner",
                    model=model,
                    source=source,
                    scenario=scenario,
                    policy=policy,
                    personal=personal,
                )
            )
    return cases


async def launch(case, scheduled):
    vk = {"mode": "api"}
    delegated_schedule = scheduled and case.owner.id != case.maria.id
    plan = map_social_plan(
        {
            "task_plan": {
                "source_scope": "selected",
                "source_ids": [case.source.id],
                "vk_access": vk,
                "scenario_id": case.scenario.id,
                **({"collection": {"queries": ["original"]}} if delegated_schedule else {}),
                "trigger": {"type": "schedule", "cron": "0 9 * * *"} if scheduled else {"type": "once"},
            },
            "collect_before_analyze": True,
        },
        job_type="analyze",
        bindings=(Binding(name="vk", capability="vk.posts.read", resource_id=case.source.id, vk_access=vk),),
    )
    plan = plan.model_copy(update={"pay_with_own_account": True})
    with actor(case.owner, case.tenant, "owner"):
        task = await task_service.create(CreateTask(title="Offline billing", visibility="shared"))
        ref = await execution_plan_service.publish(task.id, task.version, plan.model_dump_json(), require_runnable=True)
        version = ref.task_version
        if case.owner.id != case.maria.id:
            version = (
                await task_service.set_participant(
                    task.id,
                    UpdateParticipation(
                        expected_version=version,
                        user_id=case.maria.id,
                        role="collaborator",
                        enabled=True,
                        can_run=True,
                        can_edit_queries=delegated_schedule,
                    ),
                )
            ).version
        if delegated_schedule:
            previous = await task_trigger_service.configure(task.id, revision=1, expected_version=version, enabled=True)
            assert previous.enabled
    case.task_id = task.id
    with actor(case.maria, case.tenant, case.role):
        if delegated_schedule:
            ref = await edit_queries(
                task.id,
                QueryEdit(expected_version=previous.task_version, step="read_posts", queries=["delegated terms"]),
            )
            version = ref.task_version
            async with async_session_maker() as db:
                paused = await db.get(TaskTrigger, previous.trigger_id)
                assert not paused.enabled and paused.next_due_at is None and paused.revision == 2
                assert not await db.scalar(select(TaskRun.id).filter_by(task_id=task.id))
        if scheduled:
            trigger = await task_trigger_service.configure(
                task.id, revision=ref.revision, expected_version=version, enabled=True
            )
        else:
            receipt = await task_run_service.admit_manual(task.id, expected_revision=1, request_key="same-key")
            replay = await task_run_service.admit_manual(task.id, expected_revision=1, request_key="same-key")
            assert replay.replayed and replay.run_id == receipt.run_id
    if scheduled:
        with tenant_scope(case.tenant.id):
            assert (await task_trigger_service.tick(case.tenant.id, trigger.next_due_at))["enqueued"] == 1
            assert (await task_trigger_service.tick(case.tenant.id, trigger.next_due_at))["enqueued"] == 0
    with tenant_scope(case.tenant.id):
        async with async_session_maker() as db:
            run = (await db.scalars(select(TaskRun).where(TaskRun.task_id == task.id))).one()
            assert run.payer_user_id == case.owner.id and run.principal_id == case.maria.id
            job_id = run.job_id
            parsed, methodology, search = _snapshot(run, with_search=True)
            if delegated_schedule:
                assert run.revision == 2 and parsed.social_plan["collection"]["queries"] == ["delegated terms"]
                assert search["from"] and (await db.get(TaskTrigger, run.trigger_id)).principal_id == case.maria.id
            assert methodology["scenarios"][str(case.scenario.id)]["text_llm_model_id"] == case.model.id
            assert (await _authorize_step(db, run, parsed, parsed.steps[0], {}, search))[2] == case.owner.id
    case.claim = JobClaim.capture(await JobManager.claim_job(job_id, now=trigger.next_due_at if scheduled else None))
    case.version = version


async def reserve(case, *, effort=None):
    dispatch_id = uuid4().hex
    token = progress.bind(progress.ProgressSession(case.claim))
    try:
        with actor(case.maria, case.tenant, case.role), catalog_execution_scope(case.owner.id):
            assert current_catalog_owner_id() == case.owner.id
            async with async_session_maker() as db, db.begin():
                db.add(
                    LLMDispatchLease(
                        lease_id=dispatch_id,
                        scope="upstream",
                        scope_key="synthetic",
                        model_family="synthetic",
                        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                    )
                )
            request = DispatchRequest(
                model=case.model,
                purpose="analysis",
                stage="text_analysis",
                dispatch_id=dispatch_id,
                requested_output_tokens=1,
                reasoning_effort=effort,
                execution={"job_id": case.claim.job_id, "initiated_by_user_id": case.maria.id},
            )
            compat = _compat_context(None, request)
            assert (compat.actor_user_id, compat.plan_holder_user_id) == (case.maria.id, case.owner.id)
            context = DispatchContext(
                actor_user_id=case.maria.id,
                tenant_id=case.tenant.id,
                plan_holder_user_id=case.owner.id,
                plan_policy_version=case.policy.policy_version,
                catalog_id=str(case.model.catalog_id),
                credential_owner_user_id=case.model.owner_user_id,
                credential_version=1,
                delegation_consent_version=case.version,
                funding_class="personal" if case.personal else "platform",
                payer=f"personal:{case.owner.id}" if case.personal else f"tenant:{case.tenant.id}",
            )
            reserved = await AtomicLLMAdmissionService().reserve(request, context)
            return DispatchAdmission(dispatch_id, context, request, reserved=True, reservation=reserved.receipt)
    finally:
        progress.unbind(token)


async def check_unmetered(case):
    token = progress.bind(progress.ProgressSession(case.claim))
    try:
        with actor(case.maria, case.tenant, case.role), catalog_execution_scope(case.owner.id):
            await validate_unmetered_task_dispatch({"job_id": case.claim.job_id, "initiated_by_user_id": case.maria.id})
    finally:
        progress.unbind(token)


async def reject_forged_dispatches(cases, admission):
    """Exercise the SQL guard directly. Each failed insert rolls back its own cloned receipt."""
    delegated, foreign = cases
    for job_id, initiator in (
        (None, delegated.maria.id),
        (foreign.claim.job_id, delegated.maria.id),
        (delegated.claim.job_id, delegated.outsider_id),
    ):
        replacements = dict(dispatch_id=uuid4().hex, job_id=job_id, initiated_by_user_id=initiator)

        def clone(model):
            table = model.__table__
            names = [col.name for col in table.c if col.name != "id"]
            values = [
                literal(replacements[key], type_=table.c[key].type) if key in replacements else table.c[key]
                for key in names
            ]
            return insert(table).from_select(names, select(*values).where(table.c.dispatch_id == admission.dispatch_id))

        with tenant_scope(delegated.tenant.id):
            async with async_session_maker() as db:
                await db.execute(clone(LLMDispatchReceipt))
                with pytest.raises(IntegrityError, match="Non-task dispatch initiator must be the payer"):
                    await db.execute(clone(PersonalLLMDispatch))


@pytest.mark.parametrize("personal", [True, False])
@pytest.mark.parametrize("scheduled", [True, False])
async def test_concurrent_actor_separate_accounts(monkeypatch, personal, scheduled):
    require_isolated_schema()
    if os.getenv("P22_T164_DISPOSABLE") != "1":
        pytest.skip("Immutable ledger requires disposable PostgreSQL")
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", personal)
    methods = ["wall.get", "groups.getById", "users.get", "newsfeed.search"]
    monkeypatch.setattr(settings, "VK_SERVICE_KEY", "synthetic")
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_GRANTS", methods)
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_SCOPES", {method: [] for method in methods})
    cases = await accounts(personal)
    await asyncio.gather(*(launch(case, scheduled) for case in cases))
    admissions = await asyncio.gather(*(reserve(case) for case in cases))
    delegated = cases[0]
    await check_unmetered(delegated)
    if personal:
        await reject_forged_dispatches(cases, admissions[0])
        with pytest.raises(BudgetAdmissionDenied, match="Personal daily limit"):
            await reserve(delegated)
    else:
        with pytest.raises(DispatchDenial, match="token_allowance_exhausted"):
            await reserve(delegated)
    # Owner membership disappears after admission. The actor still has a grant
    # and a separately funded account, neither can substitute for the owner.
    with tenant_scope(delegated.tenant.id):
        async with async_session_maker() as db, db.begin():
            owner = await db.scalar(
                select(TenantUser).where(
                    TenantUser.tenant_id == delegated.tenant.id, TenantUser.user_id == delegated.owner.id
                )
            )
            owner.is_active = False
        with pytest.raises(BudgetAdmissionDenied, match="authorization"):
            await reserve(delegated)
        async with async_session_maker() as db, db.begin():
            restored = await db.get(TenantUser, owner.id)
            restored.is_active = True
    with actor(delegated.owner, delegated.tenant, "owner"):
        current = await task_service.get(delegated.task_id)
        await task_service.set_participant(
            current.id,
            UpdateParticipation(
                expected_version=current.version,
                user_id=delegated.maria.id,
                role="collaborator",
                enabled=scheduled,
                can_edit_queries=scheduled,
                can_run=False,
            ),
        )
    with pytest.raises(BudgetAdmissionDenied, match="authorization"):
        await reserve(delegated)
    with pytest.raises(PermissionError, match="task_authorization_lost"):
        await check_unmetered(delegated)
    for index, (case, admission) in enumerate(zip(cases, admissions, strict=True)):
        with tenant_scope(case.tenant.id):
            evidence = {
                "accounting_usage": {"prompt_tokens": 7 + index, "completion_tokens": 1},
                "accounting_cost_reported": True,
                "accounting_cost_usd": "0.001",
            }
            for _ in range(2):
                await LLMSettlementService().settle(admission, outcome="succeeded", evidence=evidence)
            async with async_session_maker() as db:
                row = (
                    await db.scalars(
                        select(LLMTokenAllowanceReservation).where(
                            LLMTokenAllowanceReservation.dispatch_id == admission.dispatch_id
                        )
                    )
                ).one()
                assert (row.actor_user_id, row.plan_holder_user_id, row.model_row_id) == (
                    case.maria.id,
                    case.owner.id,
                    case.model.id,
                )
                cycle = await db.get(LLMTokenAllowanceCycle, row.cycle_id)
                assert cycle.reserved_tokens == 0 and cycle.consumed_tokens == 8 + index
                if personal:
                    assert cycle.allowance_pool == PERSONAL_TOKEN_POOL and cycle.token_limit is None
                    assert row.credit_rate == 1
                    assert not await db.scalar(
                        select(LLMTokenAllowanceCycle.id).where(
                            LLMTokenAllowanceCycle.plan_holder_user_id == case.owner.id,
                            LLMTokenAllowanceCycle.allowance_pool == TOKEN_ALLOWANCE_POOL,
                        )
                    )
                    charge = (
                        await db.scalars(
                            select(PersonalLLMDispatch).where(PersonalLLMDispatch.dispatch_id == admission.dispatch_id)
                        )
                    ).one()
                    assert charge.payer_user_id == case.owner.id and charge.initiated_by_user_id == case.maria.id
                    budget = await db.scalar(
                        select(PersonalLLMBudgetDay).where(PersonalLLMBudgetDay.account_id == charge.account_id)
                    )
                else:
                    assert cycle.allowance_pool == TOKEN_ALLOWANCE_POOL and cycle.token_limit == 64 + index
                    budget = await db.scalar(select(LLMBudgetDay).where(LLMBudgetDay.tenant_id == case.tenant.id))
                assert budget.reserved_usd == 0 and budget.settled_usd == Decimal("0.001")

    if scheduled:
        await check_revoked_schedule(delegated, admissions[0])


async def check_revoked_schedule(case, admission):
    """Leave edit rights in place but revoke run rights before the next due time."""
    tenant_id = case.tenant.id
    with tenant_scope(tenant_id):
        # A busy run would mask the denial as an overlap. Finish the paid job first.
        await JobManager().mark_done(case.claim.job_id, claim=case.claim)
        async with async_session_maker() as db:
            trigger = (await db.scalars(select(TaskTrigger).filter_by(task_id=case.task_id))).one()
            previous = (await db.scalars(select(TaskRun).filter_by(task_id=case.task_id))).one()
            assert previous.status == "done" and trigger.enabled and trigger.principal_id == case.maria.id
        assert await task_trigger_service.tick(tenant_id, trigger.next_due_at) == {"due": 1, "failed": 1, "enqueued": 0}
        async with async_session_maker() as db:
            after = await db.get(TaskTrigger, trigger.id)
            assert after.next_due_at > trigger.next_due_at
            assert (await db.scalars(select(TaskRun.id).filter_by(task_id=case.task_id))).all() == [previous.id]
            assert (await db.scalars(select(LLMDispatchReceipt.dispatch_id).filter_by(tenant_id=tenant_id))).all() == [
                admission.dispatch_id
            ]
    with actor(case.maria, case.tenant, case.role):
        current = await task_service.get(case.task_id)
        with pytest.raises(PermissionError, match="task_run_denied"):
            await task_trigger_service.configure(
                case.task_id, revision=2, expected_version=current.version, enabled=True
            )
    with actor(case.owner, case.tenant, "owner"):
        stopped = await task_trigger_service.configure(
            case.task_id, revision=2, expected_version=current.version, enabled=False
        )
        assert not stopped.enabled
        resumed = await task_trigger_service.configure(
            case.task_id, revision=2, expected_version=stopped.task_version, enabled=True
        )
        assert resumed.enabled
        async with async_session_maker() as db:
            assert (await db.get(TaskTrigger, trigger.id)).principal_id == case.owner.id
