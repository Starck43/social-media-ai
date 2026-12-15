"""Schedule identity and memory payer boundaries on the private PostgreSQL drill."""

import asyncio

import pytest
from sqlalchemy import delete, select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.personal_catalog_context import current_catalog_owner_id
from app.models import AgentTask, Job
from app.models.billing.billing import PersonalBillingAccount
from app.models.managers.job_manager import JobManager
from app.models.scheduling.agent_task import MaintenanceSchedule
from app.services.ai.catalog_execution import run_with_job_catalog
from app.services.billing.payer import configure_current_personal_account, consent_current_user_as_task_payer
from app.tasks.bootstrap import DEFAULT_TASKS, ensure_default_tasks
from app.tasks.maintenance import tick_maintenance
from tests.jobs.test_p22_t12_system_schedules import NOW, ZONE, _move, _seed
from tests.shared.payer_cleanup import purge_task_payer_consents

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
SKIP = {"status": "skipped", "reason": "task_payer_unavailable"}


async def owner(payload):
    return current_catalog_owner_id()


@pytest.fixture
async def paid(drill, workspace, monkeypatch):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    with workspace.scope():
        await configure_current_personal_account("3")
    yield
    await purge_task_payer_consents(workspace.tenants[0].id)
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(PersonalBillingAccount).where(PersonalBillingAccount.user_id == workspace.user.id))


async def test_native_bootstrap_has_no_task_alias(drill, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        created = await asyncio.gather(ensure_default_tasks(tenant), ensure_default_tasks(tenant))
        assert sorted(created) == [0, len(DEFAULT_TASKS)]
        async with async_session_maker() as db:
            assert await db.scalar(select(AgentTask.id).where(AgentTask.tenant_id == tenant)) is None
            rows = (await db.scalars(select(MaintenanceSchedule).where(MaintenanceSchedule.tenant_id == tenant))).all()
            assert {r.name for r in rows} == DEFAULT_TASKS.keys()
            assert all(r.id > 0 and r.legacy_id is None for r in rows)


async def test_legacy_consent_never_authorizes_maintenance(paid, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant, "hourly-learn")
        await consent_current_user_as_task_payer(task)
        await _move(tenant, task)
        assert (await tick_maintenance(tenant, NOW, ZONE))["enqueued"] == 1
        async with async_session_maker() as db:
            job_id = (await db.scalars(select(Job.id).where(Job.tenant_id == tenant))).one()
        job = await JobManager().claim_job(job_id, now=NOW)
        assert await run_with_job_catalog(job, owner, {"agent_task_id": task}) == SKIP
