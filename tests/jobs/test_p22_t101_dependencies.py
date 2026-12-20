"""Synthetic consent and public-source checks on the private T101 rehearsal."""

import pytest
from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.jobs.claim_outcomes import JobClaim
from app.models import MaintenanceSchedule, Source
from app.models.managers.job_manager import JobManager
from app.services.ai.catalog_execution import run_with_job_catalog
from app.services.billing.maintenance_payer import set_maintenance_consent
from app.services.collection.source_deletion import plan_source_counts
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.tasks.bootstrap import ensure_default_tasks
from app.tasks.maintenance import check_guards, tick_maintenance
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
from tests.jobs.test_p22_t12_system_schedules import NOW, ZONE
from tests.jobs.test_p22_t97_identity_db import SKIP, owner
from tests.shared.maintenance_storage import without_schedules

pytest_plugins = ("tests.jobs.test_p22_t97_identity_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_sealed_storage_requires_consent_and_revocation_survives_restore(paid, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with without_schedules(seal=True):
            await ensure_default_tasks(tenant)
            async with async_session_maker() as db, db.begin():
                cursor = await db.scalar(
                    select(MaintenanceSchedule).where(
                        MaintenanceSchedule.tenant_id == tenant, MaintenanceSchedule.name == "hourly-learn"
                    )
                )
                cursor.next_run_at = NOW
                schedule_id = cursor.id
            with workspace.scope(1), pytest.raises(PermissionError):
                await set_maintenance_consent(schedule_id)
            consent = await set_maintenance_consent(schedule_id)
            assert await tick_maintenance(tenant, NOW, ZONE) == {"due": 1, "enqueued": 1, "failed": 0}
            async with async_session_maker() as db:
                cursor = await db.get(MaintenanceSchedule, schedule_id)
                assert cursor.last_consent_id == consent
            job = await JobManager.claim_job(cursor.last_job_id, now=NOW)
            assert job.agent_task_id is None
            assert await run_with_job_catalog(job, owner, {}) == workspace.user.id
            revoked = await set_maintenance_consent(schedule_id, revoke=True)
            assert revoked != consent
            assert await run_with_job_catalog(job, owner, {}) == SKIP
            await JobManager().mark_done(job.id, SKIP, claim=JobClaim.capture(job))
        assert await set_maintenance_consent(schedule_id, revoke=True) == revoked
        assert await run_with_job_catalog(job, owner, {}) == SKIP


async def test_missing_consent_fence_stops_an_otherwise_sealed_store(drill, workspace):
    with workspace.scope():
        async with without_schedules(seal=True):
            async with async_session_maker() as db:
                await db.execute(
                    text("ALTER TABLE t12_drill.maintenance_consents DISABLE TRIGGER maintenance_consents_validate")
                )
                with pytest.raises(RuntimeError, match="maintenance guard missing"):
                    await check_guards(db)
                await db.rollback()


async def test_card_binding_remains_scoped_across_reversal(drill, workspace, vk_sources):
    own, foreign = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with without_schedules(seal=True):
            task = await task_service.create(CreateTask(title="Synthetic public-source binding"))
            with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
                await execution_plan_service.preview(task.id, _vk_collect(foreign))
            plan = await execution_plan_service.publish(task.id, task.version, _vk_collect(own))
            admitted = await execution_plan_service.load_for_admission(task.id, plan.revision)
            assert admitted.resources[0].selection.resource_id == own
            async with async_session_maker() as db:
                assert await plan_source_counts(db, tenant, [own, foreign]) == {own: 1}
        again = await execution_plan_service.load_for_admission(task.id, plan.revision)
        assert again.resources[0].selection.resource_id == own
        async with async_session_maker() as db:
            assert await plan_source_counts(db, tenant, [own, foreign]) == {own: 1}
            for key in vk_sources:
                source = await db.get(Source, key)
                assert source.is_active and not source.lane_private
                assert source.owner_task_id is None and source.owner_card_id is None
