"""Rollback-only exercise of surviving PostgreSQL triggers. Never installs a live guard."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError

from app.core.database import async_session_maker
from app.models import Job, PersonalBillingAccount, PersonalLLMDispatch, Source, TaskBillingPayer
from app.models.analysis.agent_scenario import AgentScenario
from app.models.llm.llm_dispatch_receipt import LLMDispatchReceipt
from app.tasks.maintenance import check_guards
from scripts.rehearse_task_fence import _check_target
from tests.shared.legacy_schedules import AgentTask
from tests.shared.maintenance_storage import contract_schedules

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _refused(db, statement, reason):
    with pytest.raises(IntegrityError, match=reason) as error:
        async with db.begin_nested():
            await db.execute(statement)
    assert error.value.orig.sqlstate == "23514"


async def test_surviving_guards_and_rollback(drill, workspace, vk_sources):
    tenant, other = (item.id for item in workspace.tenants)
    user = workspace.user.id
    now = datetime.now(timezone.utc)
    async with async_session_maker() as db:
        await _check_target(db)
        task = AgentTask(tenant_id=tenant, name="Synthetic", cron_expr="0 8 * * *", job_type="collect")
        account = PersonalBillingAccount(
            user_id=user, configured_at=now, daily_limit_usd=1, policy_version="personal-daily-cap-v1"
        )
        scenario = AgentScenario(tenant_id=tenant, name="Synthetic")
        db.add_all([task, account, scenario])
        await db.flush()
        task_id = task.id
        consent = dict(tenant_id=tenant, agent_task_id=task_id, payer_user_id=user, consented_by_user_id=user)
        await db.execute(insert(TaskBillingPayer).values(**consent, consent_version=1))
        receipt = dict(
            tenant_id=tenant,
            purpose="analysis",
            stage="text_analysis",
            prepared_at=now,
            utc_day=now.date(),
            llm_model_row_id=1,
            llm_provider_row_id=1,
            model_id="synthetic",
            provider_name="synthetic",
            tariff_state="free",
            input_cost_per_1k=0,
            output_cost_per_1k=0,
            pricing_policy_version="provider-price-v1",
        )
        old = receipt | dict(dispatch_id=uuid4().hex, agent_task_id=task_id)
        native = receipt | dict(dispatch_id=uuid4().hex)
        payer = dict(account_id=account.id, payer_user_id=user, initiated_by_user_id=user)
        await db.execute(insert(LLMDispatchReceipt).values(**old))
        # Simulate a previously deleted task. History survives outside the savepoint.
        await db.execute(delete(AgentTask).where(AgentTask.id == task_id))
        history = select(TaskBillingPayer.consent_version).where(TaskBillingPayer.agent_task_id == task_id)
        snapshot = select(LLMDispatchReceipt.agent_task_id).where(LLMDispatchReceipt.dispatch_id == old["dispatch_id"])
        savepoint = await db.begin_nested()
        await contract_schedules(db)
        assert (await db.scalars(history)).all() == [1]
        assert await db.scalar(snapshot) == task_id
        stale = "Retired schedule reference"
        await _refused(db, insert(TaskBillingPayer).values(**consent, consent_version=2), stale)
        await _refused(db, insert(LLMDispatchReceipt).values(**native, agent_task_id=task_id), stale)
        await _refused(db, insert(PersonalLLMDispatch).values(**old, **payer), stale)
        await _refused(
            db,
            insert(PersonalLLMDispatch).values(**old, **payer).values(agent_task_id=None),
            "Retired schedule receipt",
        )
        await db.execute(insert(LLMDispatchReceipt).values(**native))
        dispatch = insert(PersonalLLMDispatch).values(**native, **payer)
        await _refused(db, dispatch.values(initiated_by_user_id=None), "initiator must be the payer")
        await _refused(db, dispatch.values(llm_model_row_id=2), "receipt identity")
        admitted = (
            await db.execute(
                dispatch.returning(
                    PersonalLLMDispatch.dispatch_id,
                    PersonalLLMDispatch.payer_user_id,
                    PersonalLLMDispatch.agent_task_id,
                )
            )
        ).one()
        assert tuple(admitted) == (native["dispatch_id"], user, None)
        job = insert(Job).values(tenant_id=tenant, job_type="collect", status="pending", run_at=now)
        await _refused(db, job.values(agent_task_id=task_id), "t101_jobs_without_schedules")
        assert (await db.execute(job.returning(Job.tenant_id, Job.status, Job.agent_task_id))).one() == (
            tenant,
            "pending",
            None,
        )
        source = update(Source).where(Source.id == vk_sources[0])
        await _refused(db, source.values(owner_task_id=task_id), stale)
        for stmt in (source, update(AgentScenario).where(AgentScenario.id == scenario.id)):
            await _refused(db, stmt.values(tenant_id=other), "Workspace ownership is immutable")
        assert await db.scalar(source.values(owner_task_id=None).returning(Source.id)) == vk_sources[0]
        await savepoint.rollback()
        assert await check_guards(db) is True
        assert (await db.scalars(history)).all() == [1]
        assert await db.scalar(snapshot) == task_id
        assert (
            await db.scalar(
                select(LLMDispatchReceipt.id).where(LLMDispatchReceipt.dispatch_id == native["dispatch_id"])
            )
            is None
        )
        await db.rollback()


async def test_contraction_stops_on_retained_schedule(drill, workspace):
    async with async_session_maker() as db:
        await _check_target(db)
        task = AgentTask(
            tenant_id=workspace.tenants[0].id,
            name="Retained",
            cron_expr="0 8 * * *",
            job_type="collect",
            is_active=False,
        )
        db.add(task)
        await db.flush()
        await db.begin_nested()
        with pytest.raises(RuntimeError, match="Expected empty synthetic schedules"):
            await contract_schedules(db)
        assert await check_guards(db) is True
        assert await db.scalar(select(AgentTask.id).where(AgentTask.id == task.id)) == task.id
        await db.rollback()


@pytest.mark.parametrize("personal", [True, False])
@pytest.mark.parametrize("operation", ["consent", "worker"])
async def test_retired_schedule_has_no_payer(drill, workspace, monkeypatch, personal, operation):
    from app.core.config import settings
    from app.models.managers.personal_billing_manager import PersonalBillingError
    from app.services.billing.payer import consent_current_user_as_task_payer, resolve_scheduled_task_payer
    from tests.shared.maintenance_storage import without_schedules

    tenant = workspace.tenants[0].id
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", personal)
    with workspace.scope():
        async with without_schedules(seal=True):
            with pytest.raises(PersonalBillingError, match="retired_schedule_reference"):
                if operation == "consent":
                    await consent_current_user_as_task_payer(71)
                else:
                    await resolve_scheduled_task_payer(task_id=71, tenant_id=tenant)
        async with async_session_maker() as db:
            assert await db.scalar(select(TaskBillingPayer.id).where(TaskBillingPayer.tenant_id == tenant)) is None


async def test_retained_consent_cannot_reserve_after_contraction(drill, workspace, monkeypatch):
    from app.core.config import settings
    from app.models import PersonalLLMBudgetDay
    from app.models.managers.personal_billing_manager import PersonalBillingError

    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    tenant = workspace.tenants[0].id
    user = workspace.user.id
    with workspace.scope():
        async with async_session_maker() as db:
            task = AgentTask(tenant_id=tenant, name="Synthetic payer", cron_expr="0 8 * * *", job_type="collect")
            db.add(task)
            db.add(
                PersonalBillingAccount(
                    user_id=user,
                    configured_at=datetime.now(timezone.utc),
                    daily_limit_usd=1,
                    policy_version="personal-daily-cap-v1",
                )
            )
            await db.flush()
            key = task.id
            await db.execute(
                insert(TaskBillingPayer).values(
                    tenant_id=tenant,
                    agent_task_id=key,
                    payer_user_id=user,
                    consented_by_user_id=user,
                    consent_version=1,
                )
            )
            await db.execute(delete(AgentTask).where(AgentTask.id == key))
            point = await db.begin_nested()
            await contract_schedules(db)
            dispatch = uuid4().hex
            with pytest.raises(PersonalBillingError, match="retired_schedule_reference"):
                await PersonalLLMBudgetDay.objects.reserve_dispatch(
                    None,
                    purpose="analysis",
                    stage="text_analysis",
                    execution={"agent_task_id": key},
                    dispatch_id=dispatch,
                    session=db,
                )
            for model in (LLMDispatchReceipt, PersonalLLMDispatch):
                assert await db.scalar(select(model.dispatch_id).where(model.dispatch_id == dispatch)) is None
            await point.rollback()
            assert await check_guards(db)
            assert (
                await db.scalar(select(TaskBillingPayer.agent_task_id).where(TaskBillingPayer.tenant_id == tenant))
                == key
            )
            await db.rollback()
