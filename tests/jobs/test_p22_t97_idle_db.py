"""Measure minute polls against idle tenants on the private T85 socket."""

from datetime import timedelta
from time import perf_counter

import pytest
from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.jobs.dispatcher import run_job_now
from app.models import Job
from app.tasks.maintenance import tick_maintenance
from tests.jobs.test_p22_t12_system_schedules import NOW, ZONE, _move, _seed

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

EMPTY = {
    "documents.approvals.expire": {"expired": 0},
    "comms.outbox.dispatch": {
        "job": "comms.outbox.dispatch",
        "handled": 0,
        "denied": 0,
        "uncertain": 0,
        "deferred": 0,
    },
    "planner.reminders.dispatch": {
        "reminders": {"sent": 0, "deferred": 0, "skipped": 0},
        "escalations": {"scheduled": 0, "already_escalated": 0},
        "deliveries": {"sent": 0, "blocked": 0, "unknown": 0, "deferred": 0},
    },
}


async def test_empty_minute_queues(drill, workspace):
    """Observe actual dispatch and completion, including a repeated tick."""
    async with async_session_maker() as lock:
        assert await lock.scalar(text("SELECT pg_try_advisory_xact_lock(1370093)"))
        for index, tenant in enumerate(workspace.tenants):
            with workspace.scope(index):
                for name in ("comms-outbox-dispatch", "document-approvals-expire", "planner-reminders-dispatch"):
                    await _move(tenant.id, await _seed(tenant.id, name))
                for minute in range(3):
                    now = NOW + timedelta(minutes=minute)
                    start = perf_counter()
                    stats = await tick_maintenance(tenant.id, now, ZONE)
                    admission_ms = (perf_counter() - start) * 1000
                    assert stats == {"due": 3, "enqueued": 3, "failed": 0}
                    assert (await tick_maintenance(tenant.id, now, ZONE))["enqueued"] == 0
                    async with async_session_maker() as db:
                        jobs = (
                            await db.scalars(
                                select(Job).where(
                                    Job.tenant_id == tenant.id, Job.status == "pending", Job.run_at == now
                                )
                            )
                        ).all()
                    assert len(jobs) == 3 and {job.job_type for job in jobs} == EMPTY.keys()
                    start = perf_counter()
                    for job in jobs:
                        receipt = await run_job_now(job.id, allow_retry=False)
                        assert receipt["status"] == "done", receipt
                        assert receipt["result"] == EMPTY[job.job_type]
                    handler_ms = (perf_counter() - start) * 1000
                    print(
                        f"idle tenant={index} minute={minute} empty_jobs={len(jobs)} {admission_ms=:.2f} {handler_ms=:.2f}"
                    )
