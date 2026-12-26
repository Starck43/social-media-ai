"""Authority for issued references across private storage retirement and restore."""

import os

import pytest

from app.core.config import settings
from app.core.tenant_context import tenant_scope
from app.models import PersonalLLMBudgetDay
from app.models.managers.personal_billing_manager import PersonalBillingError
from app.services.billing.payer import (
    configure_current_personal_account,
    consent_current_user_as_task_payer,
    resolve_scheduled_task_payer,
)
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import (
    committed_contraction,
    observed_schedule_imports,
    observed_sql,
)

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db", "tests.shared.collect_handoff")
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize("personal", [True, False])
async def test_foreign_schedule_is_not_a_payer_reference(drill, workspace, monkeypatch, personal):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", personal)
    tenant = workspace.tenants[0].id
    with workspace.scope():
        schedule = await create_legacy_schedule(name="Scoped", cron_expr="@once", job_type="collect")
        if personal:
            await configure_current_personal_account("5")
        with pytest.raises(PersonalBillingError, match="retired_schedule_reference"):
            await consent_current_user_as_task_payer(schedule.id)
    with workspace.scope(1):
        with pytest.raises(PersonalBillingError):
            await consent_current_user_as_task_payer(schedule.id)
    for scope in (workspace.scope(1), tenant_scope(tenant, bypass=True)):
        with scope, observed_sql() as statements, observed_schedule_imports() as imports:
            with pytest.raises(PersonalBillingError):
                await resolve_scheduled_task_payer(task_id=schedule.id, tenant_id=tenant)
            assert not statements and not imports


@pytest.mark.parametrize("operation", ["consent", "worker", "reservation"])
async def test_oversized_schedule_stops_before_sql(drill, workspace, operation):
    tenant = workspace.tenants[0].id
    key = 2**31
    with workspace.scope(), observed_schedule_imports() as imports, observed_sql() as statements:
        with pytest.raises(PersonalBillingError):
            if operation == "consent":
                await consent_current_user_as_task_payer(key)
            elif operation == "worker":
                await resolve_scheduled_task_payer(task_id=key, tenant_id=tenant)
            else:
                await PersonalLLMBudgetDay.objects.reserve_dispatch(
                    None, purpose="analysis", stage="text_analysis", execution={"agent_task_id": key}
                )
        assert not statements and not imports


async def test_existing_schedule_cannot_restore_payer_lookup_even_with_explicit_worker_scope(drill, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        schedule = await create_legacy_schedule(name="Inactive", cron_expr="@once", job_type="collect", is_active=False)
        await configure_current_personal_account("5")
        with observed_sql() as statements, pytest.raises(PersonalBillingError, match="retired_schedule_reference"):
            await consent_current_user_as_task_payer(schedule.id)
        assert not any("task_billing_payers" in q or "agent_tasks" in q for q in statements)
    with tenant_scope(None), observed_sql() as statements:
        with pytest.raises(PersonalBillingError, match="retired_schedule_reference"):
            await resolve_scheduled_task_payer(task_id=schedule.id, tenant_id=tenant)
    assert not statements


async def test_retired_payer_after_committed_contraction_and_restoration(drill, workspace):
    if not os.getenv("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires a named private contraction clone")
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with committed_contraction():
            with observed_schedule_imports() as imports, observed_sql() as statements:
                with pytest.raises(PersonalBillingError, match="retired_schedule_reference"):
                    await resolve_scheduled_task_payer(task_id=71, tenant_id=tenant)
            assert not imports and not statements
        schedule = await create_legacy_schedule(name="Restored", cron_expr="@once", job_type="collect")
        await configure_current_personal_account("5")
        with pytest.raises(PersonalBillingError, match="retired_schedule_reference"):
            await consent_current_user_as_task_payer(schedule.id)
        with pytest.raises(PersonalBillingError, match="retired_schedule_reference"):
            await resolve_scheduled_task_payer(task_id=schedule.id, tenant_id=tenant)


@pytest.mark.parametrize("kind, size", [("receipt", 32), ("attempt", 64)])
async def test_absent_history_cannot_create_attribution(drill, workspace, kind, size):
    from app.models.managers.personal_billing_manager import PersonalBillingUnavailable
    from app.services.billing.payer import consent_legacy_identity

    with workspace.scope():
        await configure_current_personal_account("5")
        with pytest.raises(PersonalBillingUnavailable, match="Exact legacy financial identity is unavailable"):
            await consent_legacy_identity(source_kind=kind, source_identity="f" * size)
