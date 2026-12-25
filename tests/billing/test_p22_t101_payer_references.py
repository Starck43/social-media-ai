"""Authority for issued references across private storage retirement and restore."""

import os
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import PersonalLLMBudgetDay
from app.models.managers.personal_billing_manager import PersonalBillingError
from app.services.billing.payer import (
    configure_current_personal_account,
    consent_current_user_as_task_payer,
    resolve_scheduled_task_payer,
)
from app.services.social.connector_authorizations import AuthorizationUnavailable
from app.services.social.telegram_runtime_access import _require_schedule
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import (
    committed_contraction,
    observed_schedule_imports,
    observed_sql,
    without_schedules,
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
        await consent_current_user_as_task_payer(schedule.id)
    with workspace.scope(1):
        with pytest.raises(PersonalBillingError):
            await consent_current_user_as_task_payer(schedule.id)
    for scope in (workspace.scope(1), tenant_scope(tenant, bypass=True)):
        with scope, observed_sql() as statements, observed_schedule_imports() as imports:
            with pytest.raises(PersonalBillingError):
                await resolve_scheduled_task_payer(task_id=schedule.id, tenant_id=tenant)
            assert not statements and not imports


@pytest.mark.parametrize("operation", ["consent", "worker", "reservation", "telegram"])
async def test_oversized_schedule_stops_before_sql(drill, workspace, operation):
    tenant = workspace.tenants[0].id
    key = 2**31
    with workspace.scope(), observed_schedule_imports() as imports, observed_sql() as statements:
        if operation == "telegram":
            async with async_session_maker() as db:
                with pytest.raises(AuthorizationUnavailable):
                    await _require_schedule(db, SimpleNamespace(tenant_id=tenant, agent_task_id=key), lock=True)
        else:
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


async def test_payer_locks_only_the_schedule_key_for_consent(drill, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        schedule = await create_legacy_schedule(name="Inactive", cron_expr="@once", job_type="collect", is_active=False)
        account = await configure_current_personal_account("5")
        with observed_sql() as statements:
            await consent_current_user_as_task_payer(schedule.id)
        locked = [q for q in statements if "FOR UPDATE" in q]
        assert "FROM t12_drill.tenants " in locked[0]
        assert locked[1].startswith("SELECT t12_drill.agent_tasks.id ")
        assert "FROM t12_drill.users " in locked[2]
    # An explicit worker scope remains valid outside a request.
    with tenant_scope(None), observed_sql() as statements:
        assert (await resolve_scheduled_task_payer(task_id=schedule.id, tenant_id=tenant)).id == account.id
    reads = [q for q in statements if "FROM t12_drill.agent_tasks " in q]
    assert len(reads) == 1 and reads[0].startswith("SELECT t12_drill.agent_tasks.id ") and "FOR " not in reads[0]


@pytest.mark.parametrize("sealed", [False, True])
async def test_telegram_checks_storage_before_reading_a_schedule(drill, workspace, sealed):
    claim = SimpleNamespace(tenant_id=workspace.tenants[0].id, agent_task_id=71)
    with workspace.scope():
        async with without_schedules(seal=sealed), async_session_maker() as db:
            with observed_schedule_imports() as imports, observed_sql() as statements:
                for lock in (False, True):
                    denial = (
                        pytest.raises(AuthorizationUnavailable)
                        if sealed
                        else pytest.raises(RuntimeError, match="maintenance guard missing")
                    )
                    with denial:
                        await _require_schedule(db, claim, lock=lock)
                assert not imports and not any("FROM t12_drill.agent_tasks" in q for q in statements)


async def test_payer_and_telegram_after_committed_contraction(drill, workspace):
    if not os.getenv("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires a named private contraction clone")
    tenant = workspace.tenants[0].id
    claim = SimpleNamespace(tenant_id=tenant, agent_task_id=71)
    with workspace.scope():
        async with committed_contraction(), async_session_maker() as db:
            with observed_schedule_imports() as imports, observed_sql() as statements:
                with pytest.raises(AuthorizationUnavailable):
                    await _require_schedule(db, claim, lock=True)
                with pytest.raises(PersonalBillingError, match="retired_schedule_reference"):
                    await resolve_scheduled_task_payer(task_id=71, tenant_id=tenant)
                assert not imports and not any("FROM t12_drill.agent_tasks" in q for q in statements)
        schedule = await create_legacy_schedule(name="Restored", cron_expr="@once", job_type="collect")
        claim.agent_task_id = schedule.id
        await configure_current_personal_account("5")
        await consent_current_user_as_task_payer(schedule.id)
        assert (await resolve_scheduled_task_payer(task_id=schedule.id, tenant_id=tenant)).user_id == workspace.user.id
        async with async_session_maker() as db:
            await _require_schedule(db, claim, lock=True)


@pytest.mark.parametrize("kind, size", [("receipt", 32), ("attempt", 64)])
async def test_absent_history_cannot_create_attribution(drill, workspace, kind, size):
    from app.models.managers.personal_billing_manager import PersonalBillingUnavailable
    from app.services.billing.payer import consent_legacy_identity

    with workspace.scope():
        await configure_current_personal_account("5")
        with pytest.raises(PersonalBillingUnavailable, match="Exact legacy financial identity is unavailable"):
            await consent_legacy_identity(source_kind=kind, source_identity="f" * size)
