"""Terminal and recovery writes cannot update a historical schedule."""

from datetime import datetime, timedelta, timezone

import pytest

from app.core.database import async_session_maker
from app.jobs.claim_outcomes import JobClaim, OutcomeAck
from app.models import Job
from app.models.managers.job_manager import JobManager
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize("path", ["success", "failure", "retry", "recovery"])
@pytest.mark.parametrize("trial", [True, False, "true"])
async def test_linked_claim_never_writes_a_mirror_or_requeues(drill, workspace, path, trial):
    now = datetime.now(timezone.utc) - timedelta(hours=2)
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            schedule = await create_legacy_schedule(
                session=db,
                name="Receipt",
                job_type="learn",
                payload={"deactivate_after_success": trial},
                cron_expr="0 9 * * *",
                next_run_at=now,
                last_status="prior",
                last_error="prior failure",
                is_active=True,
            )
            job = Job(
                tenant_id=schedule.tenant_id,
                agent_task_id=schedule.id,
                job_type="learn",
                status="running",
                attempts=1,
                max_attempts=3,
                run_at=now,
                started_at=now,
                locked_at=now,
            )
            db.add(job)
        claim = JobClaim.capture(job)
        manager = JobManager()
        with observed_sql() as sql, observed_schedule_imports() as imports:
            if path == "recovery":
                assert await manager.reap_stale(timeout_minutes=30) == 1
            else:
                receipt = (
                    await manager.mark_done(job.id, claim=claim)
                    if path == "success"
                    else await manager.mark_failed(job.id, "blocked", allow_retry=path == "retry", claim=claim)
                )
                assert receipt.acknowledgement == OutcomeAck.CLAIM_LOST and receipt.result is None
        assert not imports and not any("t12_drill.agent_tasks" in q for q in sql)
        async with async_session_maker() as db:
            current = await db.get(Job, job.id)
            assert current.status == ("failed" if path == "recovery" else "running")
            assert current.attempts == 1 and current.run_at == now
            row = await db.get(type(schedule), schedule.id)
            assert (row.last_status, row.last_error, row.last_run_at) == ("prior", "prior failure", None)
            assert row.next_run_at == now and row.is_active and row.payload == {"deactivate_after_success": trial}
