"""Terminal writes need only the strict trial flag. Only a digest checkpoint may refresh the mirror."""

from datetime import timedelta

import pytest
from sqlalchemy import select, update

from app.core.database import async_session_maker
from app.jobs.claim_outcomes import JobClaim
from app.models.managers.job_manager import JobManager
from app.tasks.schedule_storage import ScheduleRetired
from tests.jobs.test_p22_t12_system_schedules import NOW
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import contract_schedules, observed_schedule_imports, observed_sql

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _target(db, payload):
    row = await create_legacy_schedule(
        session=db,
        name="Receipt",
        job_type="learn",
        payload=payload,
        cron_expr="0 9 * * *",
        next_run_at=NOW + timedelta(days=1),
        last_status="prior",
        last_error="prior failure",
        is_active=True,
    )
    return type(row), JobClaim(77, row.tenant_id, "learn", row.id, 1, NOW)


@pytest.mark.parametrize(
    "payload,stop",
    [
        ({"deactivate_after_success": True}, True),
        ({"deactivate_after_success": False}, False),
        ({"deactivate_after_success": "true"}, False),
        ({"deactivate_after_success": 1}, False),
        ({"deactivate_after_success": None}, False),
        ({"deactivate_after_success": {"enabled": True}}, False),
        ({"other": True}, False),
    ],
)
async def test_only_a_boolean_trial_stops_without_reading_the_schedule(drill, workspace, payload, stop):
    with workspace.scope():
        async with async_session_maker() as db:
            model, claim = await _target(db, payload)
            db.expunge_all()
            with observed_sql() as sql:
                await JobManager._write_task_outcome(db, claim, status="ok", error=None, completed_at=NOW)
                await db.flush()
            row = await db.get(model, claim.agent_task_id)
            assert (row.last_status, row.last_error, row.last_run_at) == ("ok", None, NOW)
            assert row.is_active is not stop and row.payload == payload
            assert row.next_run_at == (None if stop else NOW + timedelta(days=1))
            (read,) = [q for q in sql if "FROM t12_drill.agent_tasks" in q]
            assert "FOR UPDATE" in read and "agent_tasks.payload ->" in read
            assert "agent_tasks.name" not in read and "agent_tasks.trigger_config" not in read
            (write,) = [q for q in sql if q.startswith("UPDATE t12_drill.agent_tasks ")]
            assert "tenant_id" in write.partition("WHERE")[2]
            assert "RETURNING" in write and "payload" not in write
            assert ("next_run_at=" in write) is stop
            await db.rollback()


@pytest.mark.parametrize("stop", [True, False])
async def test_success_uses_the_locked_flag_even_with_a_cached_schedule(drill, workspace, stop):
    with workspace.scope():
        async with async_session_maker() as db:
            model, claim = await _target(db, {"deactivate_after_success": not stop})
            cached = await db.get(model, claim.agent_task_id)
            # Simulate a worker which has already read the schedule before a configuration change.
            await db.execute(
                update(model)
                .where(model.id == claim.agent_task_id, model.tenant_id == claim.tenant_id)
                .values(payload={"deactivate_after_success": stop})
                .execution_options(synchronize_session=False)
            )
            assert cached.payload["deactivate_after_success"] is not stop
            await JobManager._write_task_outcome(db, claim, status="ok", error=None, completed_at=NOW)
            await db.flush()
            current = await db.get(model, claim.agent_task_id, populate_existing=True)
            assert current.payload["deactivate_after_success"] is stop
            assert current.is_active is not stop
            assert current.next_run_at == (None if stop else NOW + timedelta(days=1))
            await db.rollback()


async def test_terminal_failure_never_reads_payload_or_loses_the_callers_rollback(drill, workspace):
    with workspace.scope():
        async with async_session_maker() as db:
            model, claim = await _target(db, {"deactivate_after_success": True})
            point = await db.begin_nested()
            with observed_sql() as sql:
                await JobManager._write_task_outcome(db, claim, status="failed", error="blocked", completed_at=NOW)
                await db.flush()
            failed = await db.get(model, claim.agent_task_id, populate_existing=True)
            assert (failed.last_status, failed.last_error, failed.last_run_at) == ("failed", "blocked", NOW)
            assert failed.is_active and failed.next_run_at == NOW + timedelta(days=1)
            await point.rollback()
            restored = await db.get(model, claim.agent_task_id, populate_existing=True)
            assert (restored.last_status, restored.last_error) == ("prior", "prior failure")
            assert not any("FROM t12_drill.agent_tasks" in q for q in sql)
            (write,) = [q for q in sql if q.startswith("UPDATE t12_drill.agent_tasks ")]
            assert "RETURNING" in write and "payload" not in write and "next_run_at" not in write
            await db.rollback()


async def test_non_digest_claim_cannot_request_a_mirror_write(drill, workspace):
    with workspace.scope():
        async with async_session_maker() as db:
            model, claim = await _target(db, {})
            with pytest.raises(RuntimeError, match="task outcome target unavailable"):
                await JobManager._write_task_outcome(
                    db, claim, status="ok", error=None, completed_at=NOW, refresh_alias=True
                )
            assert (await db.get(model, claim.agent_task_id, populate_existing=True)).last_status == "prior"
            await db.rollback()


@pytest.mark.parametrize("path", ["success", "failure", "checkpoint", "stopped"])
async def test_outcome_fence_before_sql_and_handback_after_physical_removal(drill, workspace, path):
    async def project(db, claim):
        if path == "stopped":
            return await JobManager._write_stopped_task_outcome(
                db, claim.tenant_id, claim.agent_task_id, attempt_started_at=NOW, error="held", now=NOW
            )
        await JobManager._write_task_outcome(
            db,
            claim,
            status="failed" if path == "failure" else "ok",
            error="held" if path == "failure" else None,
            completed_at=NOW,
            refresh_alias=path == "checkpoint",
        )

    with workspace.scope():
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await contract_schedules(db)
            kind = "digest" if path == "checkpoint" else "learn"
            stale = JobClaim(77, workspace.tenants[0].id, kind, 71, 1, NOW)
            with observed_schedule_imports() as imports, observed_sql() as sql, pytest.raises(ScheduleRetired):
                await project(db, stale)
            assert not imports and not any("t12_drill.agent_tasks " in q for q in sql)
            assert await db.scalar(select(1)) == 1
            await point.rollback()
            model, claim = await _target(db, {})
            if path == "checkpoint":
                # A digest must never settle a replacement of another job type.
                wrong = JobClaim(77, claim.tenant_id, kind, claim.agent_task_id, 1, NOW)
                with pytest.raises(RuntimeError, match="task outcome target unavailable"):
                    await project(db, wrong)
                expected = "prior"
            else:
                await project(db, claim)
                expected = "ok" if path == "success" else "failed"
            await db.flush()
            assert (await db.get(model, claim.agent_task_id, populate_existing=True)).last_status == expected
            await db.rollback()
