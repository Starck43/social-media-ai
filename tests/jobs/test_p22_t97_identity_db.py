"""Schedule identity and memory payer boundaries on the private PostgreSQL drill."""

import asyncio
from importlib import import_module

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.personal_catalog_context import current_catalog_owner_id
from app.jobs.claim_outcomes import JobClaim
from app.models import Job, TenantUser
from app.models.billing.billing import PersonalBillingAccount
from app.models.managers.job_manager import JobManager
from app.models.scheduling.maintenance import MaintenanceSchedule
from app.services.ai.catalog_execution import run_with_job_catalog
from app.services.billing.maintenance_payer import set_maintenance_consent
from app.services.billing.payer import (
    configure_current_personal_account,
    consent_current_user_as_task_payer,
    resolve_scheduled_task_payer,
)
from app.tasks.bootstrap import DEFAULT_TASKS, ensure_default_tasks
from app.tasks.maintenance import tick_maintenance
from tests.jobs.test_p22_t12_system_schedules import NOW, ZONE, _move, _seed
from tests.shared.legacy_schedules import AgentTask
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
        await db.execute(
            text("ALTER TABLE t12_drill.maintenance_consents DISABLE TRIGGER maintenance_consents_immutable")
        )
        await db.execute(
            text("DELETE FROM t12_drill.maintenance_consents WHERE tenant_id=:tenant"),
            {"tenant": workspace.tenants[0].id},
        )
        await db.execute(
            text("ALTER TABLE t12_drill.maintenance_consents ENABLE TRIGGER maintenance_consents_immutable")
        )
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
        async with async_session_maker() as db:
            cursor = await db.scalar(select(MaintenanceSchedule).where(MaintenanceSchedule.legacy_id == task))
        await set_maintenance_consent(cursor.id)
        assert await run_with_job_catalog(job, owner, {}) == SKIP
        await JobManager().mark_done(job_id, SKIP, claim=JobClaim.capture(job))
        await _move(tenant, task, rollback=True)
        assert (await resolve_scheduled_task_payer(task_id=task, tenant_id=tenant)).user_id == workspace.user.id
        async with async_session_maker() as db:
            alias = await db.get(AgentTask, task)
            assert alias.is_active and alias.next_run_at == cursor.next_run_at > NOW


@pytest.mark.parametrize("name", ["hourly-learn", "weekly-reflect"])
async def test_native_payer_requires_live_claim_and_unrevoked_consent(paid, workspace, name):
    from app.models.scheduling.maintenance import MaintenanceConsent
    from scripts.inspect_legacy_tasks import schedule_review

    tenant = workspace.tenants[0].id
    with workspace.scope():
        await ensure_default_tasks(tenant)
        review = await schedule_review(tenant)
        assert review["missing"] == []
        sid = next(r["schedule_id"] for r in review["schedules"] if r["name"] == name)
        with pytest.raises(DBAPIError, match="maintenance owns this name"):
            await _seed(tenant, name)
        async with async_session_maker() as db, db.begin():
            cursor = await db.get(MaintenanceSchedule, sid)
            cursor.next_run_at = NOW
        with workspace.scope(1), pytest.raises(PermissionError):
            await set_maintenance_consent(sid)
        first, second = await asyncio.gather(set_maintenance_consent(sid), set_maintenance_consent(sid))
        assert first == second
        assert (await tick_maintenance(tenant, NOW, ZONE))["enqueued"] == 1
        async with async_session_maker() as db:
            cursor = await db.get(MaintenanceSchedule, sid)
            assert cursor.last_consent_id == first
            job_id = cursor.last_job_id
        job = await JobManager().claim_job(job_id, now=NOW)
        assert await run_with_job_catalog(job, owner, {}) == workspace.user.id
        with workspace.scope(1):
            assert await run_with_job_catalog(job, owner, {}) == SKIP
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == tenant, TenantUser.user_id == workspace.user.id)
                .values(is_active=False)
            )
        assert await run_with_job_catalog(job, owner, {}) == SKIP
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == tenant, TenantUser.user_id == workspace.user.id)
                .values(is_active=True)
            )
        assert await run_with_job_catalog(job, owner, {}) == workspace.user.id
        with pytest.raises(DBAPIError, match="immutable"):
            async with async_session_maker() as db, db.begin():
                await db.execute(delete(MaintenanceConsent).where(MaintenanceConsent.id == first))
        assert await set_maintenance_consent(sid, revoke=True) != first
        assert await run_with_job_catalog(job, owner, {}) == SKIP
        assert await set_maintenance_consent(sid) != first
        assert await run_with_job_catalog(job, owner, {}) == SKIP


async def test_stale_attempt_and_revoked_rollback(paid, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant, "hourly-learn")
        await consent_current_user_as_task_payer(task)
        await _move(tenant, task)
        async with async_session_maker() as db:
            sid = await db.scalar(select(MaintenanceSchedule.id).where(MaintenanceSchedule.legacy_id == task))
        await set_maintenance_consent(sid)
        assert (await tick_maintenance(tenant, NOW, ZONE))["enqueued"] == 1
        async with async_session_maker() as db:
            job_id = (await db.get(MaintenanceSchedule, sid)).last_job_id
        claimed = await JobManager().claim_job(job_id, now=NOW)
        assert await run_with_job_catalog(claimed, owner, {}) == workspace.user.id
        async with async_session_maker() as db, db.begin():
            current = await db.get(Job, job_id)
            current.attempts += 1
        assert await run_with_job_catalog(claimed, owner, {}) == SKIP
        assert await run_with_job_catalog(current, owner, {}) == workspace.user.id
        await JobManager().mark_done(job_id, {}, claim=JobClaim.capture(current))
        await set_maintenance_consent(sid, revoke=True)
        with pytest.raises(ValueError, match="original payer"):
            await _move(tenant, task, rollback=True)
        async with async_session_maker() as db:
            assert not (await db.get(AgentTask, task)).is_active
            assert (await db.get(MaintenanceSchedule, sid)).enabled


async def test_migration_preserves_old_receipt_and_refuses_loss(drill, workspace):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from app.models.audit.action_audit_event import ActionAuditEvent
    from app.tasks.maintenance import definition_hash, previous_job

    migration = import_module("tests.fixtures.historical.versions.0178_p22t97_schedule_identity")

    def change(conn, step):
        with Operations.context(MigrationContext.configure(conn)):
            step()

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant, "calendar-sync", is_active=False, next_run_at=None)
        async with async_session_maker() as db:
            conn = await db.connection()
            await conn.run_sync(change, migration.downgrade)
            job = Job(tenant_id=tenant, job_type="calendar.sync", payload={}, status="done", run_at=NOW)
            db.add(job)
            await db.flush()
            await ActionAuditEvent.objects.record_success(
                session=db,
                actor_kind="scheduler",
                actor_id="scheduler",
                action="scheduling.task_admit",
                resource_kind="agent_task",
                resource_id=task,
                job_id=job.id,
            )
            await db.execute(
                text(
                    """INSERT INTO t12_drill.maintenance_schedules
                (tenant_id,legacy_id,name,definition_hash,enabled,next_run_at,last_run_at,last_job_id)
                VALUES (:tenant,:task,'calendar-sync',:digest,true,:now,:now,:job)"""
                ),
                dict(tenant=tenant, task=task, digest=definition_hash("calendar-sync"), now=NOW, job=job.id),
            )
            for status, error in (("pending", None), ("running", None), ("failed", "Cancelled by operator")):
                job.status, job.error = status, error
                await db.flush()
                with pytest.raises(RuntimeError, match="drain and reconcile"):
                    await conn.run_sync(change, migration.upgrade)
            job.status, job.error = "done", None
            await db.flush()
            await conn.run_sync(change, migration.upgrade)
            cursor = await db.scalar(select(MaintenanceSchedule).where(MaintenanceSchedule.legacy_id == task))
            assert cursor.legacy_receipt and cursor.next_run_at == NOW
            assert (await previous_job(db, cursor)).id == job.id
            db.add(
                MaintenanceSchedule(
                    tenant_id=tenant,
                    name="hourly-learn",
                    definition_hash=definition_hash("hourly-learn"),
                    enabled=True,
                    next_run_at=NOW,
                )
            )
            await db.flush()
            with pytest.raises(RuntimeError, match="preserve maintenance history"):
                await conn.run_sync(change, migration.downgrade)
            await db.rollback()
