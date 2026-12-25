"""Measure minute polls against idle tenants on the private T85 socket."""

import asyncio
from datetime import timedelta
from time import perf_counter

import pytest
from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.jobs.dispatcher import run_job_now
from app.models import DocumentApproval, Job
from app.models.audit.action_audit_event import ActionAuditEvent
from app.models.scheduling.maintenance import MaintenanceSchedule
from app.tasks.maintenance import tick_maintenance
from tests.jobs.test_p22_t03_execution_plan_db import _connection
from tests.jobs.test_p22_t12_system_schedules import NOW, ZONE, _move, _seed
from tests.shared.maintenance_queues import approval, outbox, reminder

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

MINUTE = timedelta(minutes=1)


async def test_empty_minute_queues(drill, workspace):
    async with async_session_maker() as lock:
        assert await lock.scalar(text("SELECT pg_try_advisory_xact_lock(1370093)"))
        for index, tenant in enumerate(workspace.tenants):
            with workspace.scope(index):
                for name in ("comms-outbox-dispatch", "document-approvals-expire", "planner-reminders-dispatch"):
                    await _move(tenant.id, await _seed(tenant.id, name))
                for minute in range(3):
                    now = NOW + MINUTE * minute
                    start = perf_counter()
                    stats = await tick_maintenance(tenant.id, now, ZONE)
                    admission_ms = (perf_counter() - start) * 1000
                    assert stats == {"due": 3, "enqueued": 0, "failed": 0}
                    assert (await tick_maintenance(tenant.id, now, ZONE))["due"] == 0
                    async with async_session_maker() as db:
                        assert await db.scalar(select(Job.id).where(Job.tenant_id == tenant.id)) is None
                        assert (
                            await db.scalar(
                                select(ActionAuditEvent.id).where(
                                    ActionAuditEvent.tenant_id == tenant.id,
                                    ActionAuditEvent.action.in_(
                                        ("scheduling.task_admit", "scheduling.maintenance_admit")
                                    ),
                                )
                            )
                            is None
                        )
                        rows = (
                            await db.scalars(
                                select(MaintenanceSchedule).where(MaintenanceSchedule.tenant_id == tenant.id)
                            )
                        ).all()
                        assert len(rows) == 3
                        assert all(
                            r.next_run_at == now + MINUTE
                            and r.last_job_id is None
                            and r.last_run_at is None
                            and r.last_checked_at == now
                            and r.last_skip_reason == "empty"
                            for r in rows
                        )
                    print(f"idle tenant={index} minute={minute} empty_jobs=0 {admission_ms=:.2f}")


async def test_late_commit_rechecked_once_and_receipt_preserved(drill, workspace):
    tenant, other = (t.id for t in workspace.tenants)
    name = "document-approvals-expire"
    with workspace.scope(1):
        await _move(other, await _seed(other, name))
    with workspace.scope():
        task = await _seed(tenant, name)
        await _move(tenant, task)
        async with async_session_maker() as writer, writer.begin():
            row = await approval(writer, tenant, workspace.user.id, NOW)
            assert await tick_maintenance(tenant, NOW, ZONE) == {"due": 1, "enqueued": 0, "failed": 0}
        with workspace.scope(1):
            assert await tick_maintenance(other, NOW, ZONE) == {"due": 1, "enqueued": 0, "failed": 0}
        start = perf_counter()
        ticks = await asyncio.gather(*(tick_maintenance(tenant, NOW + MINUTE, ZONE) for _ in range(2)))
        assert sum(t["enqueued"] for t in ticks) == 1 and not any(t["failed"] for t in ticks)
        print(f"catchup concurrent_ms={(perf_counter()-start)*1000:.2f}")
        async with async_session_maker() as db:
            job = (await db.scalars(select(Job).where(Job.tenant_id == tenant))).one()
            assert job.run_at == NOW + MINUTE and job.job_type == "documents.approvals.expire"
            cursor = await db.scalar(select(MaintenanceSchedule).where(MaintenanceSchedule.legacy_id == task))
            assert cursor.last_checked_at == NOW + MINUTE and cursor.last_skip_reason is None
        assert await tick_maintenance(tenant, NOW + 2 * MINUTE, ZONE) == {"due": 1, "enqueued": 0, "failed": 0}
        async with async_session_maker() as db:
            cursor = await db.scalar(select(MaintenanceSchedule).where(MaintenanceSchedule.legacy_id == task))
            assert (
                cursor.last_skip_reason == "in_flight"
                and cursor.last_checked_at == cursor.next_run_at == NOW + 2 * MINUTE
            )
        receipt = await run_job_now(job.id, allow_retry=False)
        assert receipt["status"] == "done" and receipt["result"] == {"expired": 1}
        assert await tick_maintenance(tenant, NOW + 2 * MINUTE, ZONE) == {"due": 1, "enqueued": 0, "failed": 0}
        async with async_session_maker() as db:
            assert (await db.get(DocumentApproval, row.id)).status == "expired"
            cursor = await db.scalar(select(MaintenanceSchedule).where(MaintenanceSchedule.legacy_id == task))
            assert (
                cursor.last_job_id == job.id
                and cursor.last_run_at == NOW + MINUTE
                and cursor.next_run_at == NOW + 3 * MINUTE
            )
        from scripts.inspect_legacy_tasks import schedule_review

        report = await schedule_review(tenant)
        assert report["schedules"][0]["receipt"] == "done"
        await _move(tenant, task, rollback=True)
        from tests.shared.legacy_schedules import AgentTask

        async with async_session_maker() as db:
            assert (await db.get(AgentTask, task)).next_run_at == NOW + 3 * MINUTE


@pytest.mark.parametrize("kind", ["approved", "claimed", "reminder", "pending", "sending", "sent", "approval"])
async def test_future_then_due_boundary(drill, workspace, kind):
    tenant, user = workspace.tenants[0].id, workspace.user.id
    due = NOW + MINUTE
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            if kind in ("approved", "claimed"):
                name = "comms-outbox-dispatch"
                connection, _ = await _connection(workspace)
                await outbox(db, tenant, user, due, connection, stale=kind == "claimed")
            elif kind == "approval":
                name = "document-approvals-expire"
                await approval(db, tenant, user, due)
            else:
                name = "planner-reminders-dispatch"
                await reminder(db, tenant, user, due, kind)
        await _move(tenant, await _seed(tenant, name))
        assert await tick_maintenance(tenant, NOW, ZONE) == {"due": 1, "enqueued": 0, "failed": 0}
        assert await tick_maintenance(tenant, due, ZONE) == {"due": 1, "enqueued": 1, "failed": 0}
        assert (await tick_maintenance(tenant, due + MINUTE, ZONE))["enqueued"] == 0
