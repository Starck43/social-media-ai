"""Private PostgreSQL drill. Never run a real provider or a standing DB cutover.

For the pre-switch writer comparisons run this same selection at 0e91a840a
with its own fixture schema (see docs/archive/tasks/p22-t85.md, Historical fixtures).
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import Job
from app.models.audit.action_audit_event import ActionAuditEvent
from app.models.managers.job_manager import JobManager
from app.tasks.bootstrap import DEFAULT_TASKS, RETIRED_SOURCE_DEFAULTS, ensure_default_tasks
from app.tasks.cron import next_run_at
from scripts.migrations.schedule_links import add_schedule_sources, get_schedule_sources, lock_source_owner
from scripts.rehearse_task_fence import _check_target
from tests.p11_t12_audit_cleanup import purge_tenant_audit_events
from tests.shared.legacy_admission import LegacyAdmission
from tests.shared.legacy_enqueue import tick_tenant
from tests.shared.legacy_schedules import AgentTask
from tests.shared.legacy_source_links import LegacySourceLinks
from tests.shared.maintenance_queues import approval, outbox, reminder
from tests.shared.maintenance_storage import without_schedules

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
NOW = datetime(2026, 1, 5, 6, 5, tzinfo=timezone.utc)
ZONE = "Asia/Yekaterinburg"


@pytest.fixture
async def drill(workspace):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("destructive cutover exercise requires the private t12_drill cluster")
    async with async_session_maker() as db:
        await _check_target(db)
    yield
    for tenant in workspace.tenants:
        await purge_tenant_audit_events(tenant.id)


async def _seed(tenant, name="planner-events-daily", **changes):
    cron, kind, payload = (DEFAULT_TASKS | RETIRED_SOURCE_DEFAULTS)[name]
    values = dict(tenant_id=tenant, name=name, job_type=kind, cron_expr=cron, payload=payload, next_run_at=NOW)
    async with async_session_maker() as db, db.begin():
        row = AgentTask(**(values | changes))
        db.add(row)
        await db.flush()
        return row.id


async def _seed_minute_queue(workspace, name, due):
    tenant, user = workspace.tenants[0].id, workspace.user.id
    async with async_session_maker() as db, db.begin():
        if name == "document-approvals-expire":
            await approval(db, tenant, user, due)
        elif name == "planner-reminders-dispatch":
            await reminder(db, tenant, user, due, "reminder")
        elif name == "comms-outbox-dispatch":
            from tests.jobs.test_p22_t03_execution_plan_db import _connection

            connection, _ = await _connection(workspace)
            await outbox(db, tenant, user, due, connection)


async def _transferred(db, task):
    from app.models.scheduling.maintenance import MaintenanceSchedule

    return await db.scalar(select(MaintenanceSchedule).where(MaintenanceSchedule.legacy_id == task))


async def _inspect(tenant, task):
    from scripts.transfer_system_schedule import inspect_schedule

    async with async_session_maker() as db:
        return await inspect_schedule(db, tenant, task)


async def _move(tenant, task, *, rollback=False, expected=None):
    from scripts.transfer_system_schedule import transfer

    expected = expected or (await _inspect(tenant, task))["watermark"]
    async with async_session_maker() as db, db.begin():
        await transfer(db, tenant, task, expected, rollback=rollback)


async def _refuse_mixed_bootstrap(tenant):
    from app.models.scheduling.maintenance import MaintenanceSchedule

    async def owners():
        async with async_session_maker() as db:
            return (
                await db.execute(
                    select(MaintenanceSchedule.id, MaintenanceSchedule.name, MaintenanceSchedule.next_run_at)
                    .where(MaintenanceSchedule.tenant_id == tenant)
                    .order_by(MaintenanceSchedule.id)
                )
            ).all()

    before = await owners()
    with pytest.raises(RuntimeError, match="Schedule retirement required"):
        await ensure_default_tasks(tenant)
    assert await owners() == before


@asynccontextmanager
async def _exclusive_transfer(tenant, task):
    """A reviewed alias cannot dispatch until the private job seal is installed."""
    from app.tasks.maintenance import tick_maintenance

    before = await _inspect(tenant, task)
    assert await tick_maintenance(tenant, NOW, ZONE) == {"due": 1, "failed": 1, "enqueued": 0}
    assert await _inspect(tenant, task) == before
    async with async_session_maker() as db:
        assert await db.scalar(select(Job.id).where(Job.tenant_id == tenant)) is None
        assert await db.scalar(select(ActionAuditEvent.id).where(ActionAuditEvent.tenant_id == tenant)) is None
    async with without_schedules(alias=(tenant, task), seal=True):
        yield


async def test_handoff_serializes_bootstrap_stale_writer_replay_and_recovery(drill, workspace):
    tenant, foreign = [t.id for t in workspace.tenants]
    with workspace.scope():
        task = await _seed(tenant)
        shadow = await _inspect(tenant, task)
        assert shadow["owner"] == "legacy" and shadow["eligible"]
        await _move(tenant, task, expected=shadow["watermark"])
        assert (await _inspect(tenant, task))["owner"] == "maintenance"
        await _refuse_mixed_bootstrap(tenant)
        assert await LegacyAdmission()._admit_task_run(task, scheduled=True, now=NOW, expected_next_run_at=NOW) is None
        with pytest.raises(DBAPIError, match="maintenance"):
            await LegacyAdmission()._admit_task_run(task, now=NOW)
        for statement in (
            update(AgentTask).where(AgentTask.id == task).values(is_active=True),
            delete(AgentTask).where(AgentTask.id == task),
        ):
            with pytest.raises(DBAPIError, match="maintenance"):
                async with async_session_maker() as db, db.begin():
                    await db.execute(statement)
        from app.tasks.maintenance import tick_maintenance

        with pytest.raises(PermissionError):
            await tick_maintenance(foreign, NOW, ZONE)
        from app.models.scheduling.maintenance import MaintenanceSchedule
        from app.tasks.maintenance import definition_hash

        async with async_session_maker() as db, db.begin():
            other = MaintenanceSchedule(
                tenant_id=foreign,
                name="planner-events-daily",
                definition_hash=definition_hash("planner-events-daily"),
                enabled=True,
                next_run_at=NOW,
            )
            db.add(other)
        async with _exclusive_transfer(tenant, task):
            assert await ensure_default_tasks(tenant) == len(DEFAULT_TASKS) - 1
            assert await ensure_default_tasks(tenant) == 0
            ticks = await asyncio.gather(*(tick_maintenance(tenant, NOW, ZONE) for _ in range(2)))
            assert sum(t["enqueued"] for t in ticks) == 1
            assert sum(t["failed"] for t in ticks) == 0

            expected = next_run_at(DEFAULT_TASKS["planner-events-daily"][0], ZONE, after=NOW)
            async with async_session_maker() as db:
                job = (await db.scalars(select(Job).where(Job.tenant_id == tenant))).one()
                assert job.agent_task_id is None and job.job_type == "planner.events.daily" and job.payload == {}
                assert job.initiated_by_user_id is None and job.run_at == NOW
                event = (await db.scalars(select(ActionAuditEvent).where(ActionAuditEvent.job_id == job.id))).one()
                cursor = await _transferred(db, task)
                assert (await db.get(MaintenanceSchedule, other.id)).next_run_at == NOW
                assert event.resource_id == str(cursor.id) and event.actor_kind == "scheduler"
                assert (event.action, event.resource_kind) == ("scheduling.maintenance_admit", "maintenance_schedule")
            assert (await tick_maintenance(tenant, expected, ZONE))["enqueued"] == 0
            from app.jobs.claim_outcomes import JobClaim

            manager = JobManager()
            claimed = await manager.claim_job(job.id, now=NOW)
            assert (await tick_maintenance(tenant, expected, ZONE))["enqueued"] == 0
        assert (await _inspect(tenant, task))["next_run_at"] == expected.isoformat()
        with pytest.raises(ValueError, match="busy"):
            await _move(tenant, task, rollback=True)
        await manager.mark_done(job.id, {"synthetic": True}, claim=JobClaim.capture(claimed))
        await _move(tenant, task, rollback=True)
        async with async_session_maker() as db:
            row = await db.get(AgentTask, task)
            assert row.is_active and row.next_run_at == expected and row.last_status == "ok"
            assert (await db.get(Job, job.id)).result == {"synthetic": True}
        assert (await tick_tenant(tenant, NOW, ZONE))["enqueued"] == 0


@pytest.mark.parametrize("name", sorted(set(DEFAULT_TASKS) - {"hourly-collect", "daily-analyze"}))
async def test_system_definition_preserves_paused_and_due_state(drill, workspace, name):
    from app.tasks.maintenance import tick_maintenance

    reference = workspace.tenants[1].id
    tenant = workspace.tenants[0].id
    with workspace.scope():
        await _seed_minute_queue(workspace, name, NOW)
        task = await _seed(tenant, name, is_active=False)
        await _move(tenant, task)
        assert (await tick_tenant(tenant, NOW, ZONE))["enqueued"] == 0
        assert (await tick_maintenance(tenant, NOW, ZONE))["enqueued"] == 0
        await _move(tenant, task, rollback=True)
        async with async_session_maker() as db, db.begin():
            row = await db.get(AgentTask, task)
            assert not row.is_active and row.next_run_at == NOW
            row.is_active = True
        await _move(tenant, task)
        assert (await tick_tenant(tenant, NOW, ZONE))["enqueued"] == 0
        async with _exclusive_transfer(tenant, task):
            assert (await tick_maintenance(tenant, NOW, ZONE))["enqueued"] == 1
    with workspace.scope(1):
        original = await _seed(reference, name)
        assert (await tick_tenant(reference, NOW, ZONE))["enqueued"] == 1
        async with async_session_maker() as db:
            prior = (await db.scalars(select(Job).where(Job.agent_task_id == original))).one()
            expected_due = (await db.get(AgentTask, original)).next_run_at
    with workspace.scope():
        async with async_session_maker() as db:
            job = (await db.scalars(select(Job).where(Job.tenant_id == tenant))).one()
            cron, kind, payload = DEFAULT_TASKS[name]
            assert (job.job_type, job.payload) == (kind, payload)
            assert (job.job_type, job.payload, job.run_at, job.max_attempts, job.initiated_by_user_id) == (
                prior.job_type,
                prior.payload,
                prior.run_at,
                prior.max_attempts,
                prior.initiated_by_user_id,
            )
            assert (await _inspect(tenant, task))["next_run_at"] == expected_due.isoformat()
            assert (await _inspect(tenant, task))["next_run_at"] == next_run_at(cron, ZONE, after=NOW).isoformat()


async def test_handoff_refuses_drift_scope_and_inflight(drill, workspace):
    tenant, foreign = [t.id for t in workspace.tenants]
    with workspace.scope():
        for task in (
            await _seed(tenant, "hourly-collect"),
            await _seed(tenant, "daily-analyze"),
            await _seed(tenant, "weekly-reflect", dry_run=True),
            await _seed(tenant, "hourly-learn", payload={"min_messages": 9}),
            await _seed(tenant, "calendar-sync", cron_expr="0 0 * * *"),
        ):
            assert not (await _inspect(tenant, task))["eligible"]
            with pytest.raises(ValueError):
                await _move(tenant, task)
        task = await _seed(tenant)
        token = (await _inspect(tenant, task))["watermark"]
        with pytest.raises(ValueError):
            await _inspect(foreign, task)
        async with async_session_maker() as db, db.begin():
            row = await db.get(AgentTask, task)
            row.next_run_at += timedelta(minutes=1)
        with pytest.raises(ValueError, match="changed"):
            await _move(tenant, task, expected=token)
        async with async_session_maker() as db, db.begin():
            db.add(Job(tenant_id=tenant, job_type="planner.events.daily", agent_task_id=task, run_at=NOW))
        with pytest.raises(ValueError, match="busy"):
            await _move(tenant, task)


async def test_uncertain_job_never_rearms_either_authority(drill, workspace):
    from app.jobs.recovery_policy import OUTCOME_UNCONFIRMED_PREFIX
    from app.tasks.maintenance import tick_maintenance

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant, "calendar-sync")
        await _move(tenant, task)
        async with _exclusive_transfer(tenant, task):
            assert (await tick_maintenance(tenant, NOW, ZONE))["enqueued"] == 1
            async with async_session_maker() as db, db.begin():
                await db.execute(
                    update(Job)
                    .where(Job.tenant_id == tenant)
                    .values(status="failed", error=OUTCOME_UNCONFIRMED_PREFIX + "synthetic")
                )
            later = NOW + timedelta(days=1)
            assert (await tick_maintenance(tenant, later, ZONE))["enqueued"] == 0
        with pytest.raises(ValueError, match="busy"):
            await _move(tenant, task, rollback=True)
        assert (await tick_tenant(tenant, later, ZONE))["enqueued"] == 0


async def test_real_poller_recognizes_only_the_switched_workspace(drill, workspace):
    from app.tasks.runner import tick

    tenant, foreign = [t.id for t in workspace.tenants]
    due = datetime.now(timezone.utc) - timedelta(minutes=1)
    with workspace.scope():
        task = await _seed(tenant, "calendar-sync", next_run_at=due)
        await _move(tenant, task)
        blocked = await tick()
        assert blocked["failed"] == 1 and blocked["enqueued"] == 0
        async with without_schedules(alias=(tenant, task), seal=True):
            assert (await tick())["enqueued"] == 1
            assert (await tick())["enqueued"] == 0
    with workspace.scope(1):
        stale = await _seed(foreign, "calendar-sync", next_run_at=due, is_active=True)
    assert (await tick())["enqueued"] == 0
    with workspace.scope(1):
        async with async_session_maker() as db:
            assert (await db.get(AgentTask, stale)).next_run_at == due
            assert await db.scalar(select(Job.id).where(Job.tenant_id == foreign)) is None
    async with async_session_maker() as db:
        job = (await db.scalars(select(Job).where(Job.tenant_id == tenant))).one()
        assert job.agent_task_id is None and job.job_type == "calendar.sync"
    from app.jobs.dispatcher import _execute_claimed

    claimed = await JobManager().claim_job(job.id)
    assert (await _execute_claimed(claimed))["status"] == "done"
    with workspace.scope():
        await _move(tenant, task, rollback=True)
        async with async_session_maker() as db:
            assert (await db.get(AgentTask, task)).last_status == "ok"


async def test_transfer_blocks_unconfirmed_legacy_history_and_preserves_receipts(drill, workspace):
    from app.jobs.recovery_policy import OUTCOME_UNCONFIRMED_PREFIX

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant)
        async with async_session_maker() as db, db.begin():
            historical = Job(
                tenant_id=tenant,
                agent_task_id=task,
                job_type="planner.events.daily",
                run_at=NOW,
                status="failed",
                error=OUTCOME_UNCONFIRMED_PREFIX + "synthetic",
            )
            db.add(historical)
        with pytest.raises(ValueError, match="busy"):
            await _move(tenant, task)
        async with async_session_maker() as db, db.begin():
            await db.execute(update(Job).where(Job.id == historical.id).values(error="confirmed failure"))
        await _move(tenant, task)
        async with async_session_maker() as db:
            assert (await db.get(Job, historical.id)).agent_task_id == task
        with pytest.raises(DBAPIError, match="maintenance"):
            async with async_session_maker() as db, db.begin():
                await db.execute(update(Job).where(Job.id == historical.id).values(status="pending"))
        await _move(tenant, task, rollback=True)


async def test_broken_guard_stops_admission_and_restore(drill, workspace):
    from app.tasks.maintenance import tick_maintenance

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant)
        await _move(tenant, task)
        async with async_session_maker() as db, db.begin():
            await db.execute(text("ALTER TABLE t12_drill.jobs DISABLE TRIGGER maintenance_admission_fence"))
        try:
            stats = await tick_maintenance(tenant, NOW, ZONE)
            assert stats == {"due": 1, "enqueued": 0, "failed": 1}
            with pytest.raises(RuntimeError, match="guard missing"):
                await _move(tenant, task, rollback=True)
        finally:
            async with async_session_maker() as db, db.begin():
                await db.execute(text("ALTER TABLE t12_drill.jobs ENABLE TRIGGER maintenance_admission_fence"))
        async with _exclusive_transfer(tenant, task):
            assert (await tick_maintenance(tenant, NOW, ZONE))["enqueued"] == 1


async def test_concurrent_writer_and_mapped_alias_prevent_switch(drill, workspace):
    from app.models.planner import LegacyTaskId
    from app.services.planner.legacy_migration import AGENT_NAMESPACE

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant)
        token = (await _inspect(tenant, task))["watermark"]
        async with async_session_maker() as db, db.begin():
            await db.execute(update(AgentTask).where(AgentTask.id == task).values(is_active=False))
            with pytest.raises(DBAPIError) as error:
                await _move(tenant, task, expected=token)
            assert error.value.orig.sqlstate == "55P03"
        async with async_session_maker() as db, db.begin():
            db.add(
                LegacyTaskId(
                    tenant_id=tenant, legacy_namespace=AGENT_NAMESPACE, legacy_id=task, resolution="restricted"
                )
            )
        assert not (await _inspect(tenant, task))["eligible"]
        with pytest.raises(ValueError, match="ineligible"):
            await _move(tenant, task)


async def test_bootstrap_never_arms_source_jobs_even_after_restart(drill, workspace):
    from app.models.planner import Task
    from app.models.scheduling.maintenance import MaintenanceSchedule
    from app.tasks.maintenance import SYSTEM_NAMES

    tenant = workspace.tenants[0].id
    with workspace.scope():
        await _refuse_mixed_bootstrap(tenant)
        async with without_schedules(seal=True):
            assert await ensure_default_tasks(tenant) == len(SYSTEM_NAMES)
            assert await ensure_default_tasks(tenant) == 0
        async with async_session_maker() as db:
            rows = (await db.scalars(select(AgentTask).where(AgentTask.tenant_id == tenant))).all()
            assert not rows
            assert (
                set(await db.scalars(select(MaintenanceSchedule.name).where(MaintenanceSchedule.tenant_id == tenant)))
                == SYSTEM_NAMES
            )
            assert all(DEFAULT_TASKS[name][1] not in ("collect", "analyze") for name in SYSTEM_NAMES)
            assert not await db.scalar(select(Task.id).where(Task.tenant_id == tenant))
            assert not await db.scalar(select(Job.id).where(Job.tenant_id == tenant))


@pytest.mark.parametrize("name", ["hourly-collect", "daily-analyze"])
async def test_park_source_default_preserves_history_and_never_recreates(drill, workspace, name):
    from app.models.planner import Task
    from scripts.transfer_system_schedule import park

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant, name)
        async with async_session_maker() as db, db.begin():
            history = Job(
                tenant_id=tenant,
                agent_task_id=task,
                job_type=RETIRED_SOURCE_DEFAULTS[name][1],
                run_at=NOW,
                status="done",
                result={"synthetic": True},
            )
            db.add(history)
        await _refuse_mixed_bootstrap(tenant)
        state = await _inspect(tenant, task)
        assert state["parkable"] and not state["eligible"]
        async with async_session_maker() as db:
            await park(db, tenant, task, state["watermark"])
            await db.rollback()
        assert await _inspect(tenant, task) == state
        async with async_session_maker() as db, db.begin():
            await park(db, tenant, task, state["watermark"])
        with pytest.raises(ValueError, match="changed"):
            async with async_session_maker() as db, db.begin():
                await park(db, tenant, task, state["watermark"])
        await _refuse_mixed_bootstrap(tenant)
        async with async_session_maker() as db:
            row = await db.get(AgentTask, task)
            assert not row.is_active and row.next_run_at == NOW
            assert not await db.scalar(select(Task.id).where(Task.tenant_id == tenant))
            assert await _transferred(db, task) is None
            receipt = (await db.scalars(select(Job).where(Job.tenant_id == tenant))).one()
            assert receipt.agent_task_id == task and receipt.result == {"synthetic": True}


async def test_park_refuses_modified_paused_and_busy_source_defaults(drill, workspace):
    from scripts.transfer_system_schedule import park

    tenant = workspace.tenants[0].id
    with workspace.scope():
        changed = await _seed(tenant, "hourly-collect", payload={"dry_run": True})
        paused = await _seed(tenant, "daily-analyze", is_active=False)
        for task in (changed, paused):
            state = await _inspect(tenant, task)
            assert not state["parkable"]
            with pytest.raises(ValueError, match="not a parkable"):
                async with async_session_maker() as db, db.begin():
                    await park(db, tenant, task, state["watermark"])
        async with async_session_maker() as db, db.begin():
            row = await db.get(AgentTask, paused)
            row.is_active = True
            db.add(Job(tenant_id=tenant, agent_task_id=paused, job_type="analyze", run_at=NOW))
        state = await _inspect(tenant, paused)
        with pytest.raises(ValueError, match="busy"):
            async with async_session_maker() as db, db.begin():
                await park(db, tenant, paused, state["watermark"])
        async with async_session_maker() as db:
            assert (await db.get(AgentTask, changed)).is_active
            assert (await db.get(AgentTask, paused)).is_active


@pytest.mark.parametrize("case", range(7))
async def test_mixed_workspace_rollout_preserves_held_receipts_and_restores_authority(drill, workspace, case):
    from app.jobs.recovery_policy import OUTCOME_UNCONFIRMED_PREFIX
    from scripts.transfer_system_schedule import park

    tenant = workspace.tenants[0].id
    holds = {"calendar-sync": 12, "hourly-learn": 1} if case < 5 else {}
    with workspace.scope():
        tasks = {name: await _seed(tenant, name) for name in DEFAULT_TASKS}
        sources = {
            name: await _seed(tenant, name, is_active=not (case == 0 and name == "hourly-collect"))
            for name in RETIRED_SOURCE_DEFAULTS
        }
        async with async_session_maker() as db, db.begin():
            for name, count in holds.items():
                for index in range(count):
                    db.add(
                        Job(
                            tenant_id=tenant,
                            agent_task_id=tasks[name],
                            job_type=DEFAULT_TASKS[name][1],
                            run_at=NOW - timedelta(days=index + 1),
                            status="failed",
                            attempts=1,
                            error=OUTCOME_UNCONFIRMED_PREFIX + "synthetic",
                        )
                    )

        async def receipts():
            async with async_session_maker() as db:
                return (
                    await db.execute(
                        select(Job.id, Job.agent_task_id, Job.status, Job.error, Job.attempts)
                        .where(Job.tenant_id == tenant)
                        .order_by(Job.id)
                    )
                ).all()

        before = await receipts()
        assert len(before) == sum(holds.values())
        original = {name: await _inspect(tenant, task) for name, task in tasks.items()}
        for name, task in tasks.items():
            if name in holds:
                with pytest.raises(ValueError, match="busy"):
                    await _move(tenant, task)
            else:
                await _move(tenant, task)
        for task in sources.values():
            state = await _inspect(tenant, task)
            if state["enabled"]:
                async with async_session_maker() as db, db.begin():
                    await park(db, tenant, task, state["watermark"])
        await _refuse_mixed_bootstrap(tenant)
        for name, task in tasks.items():
            state = await _inspect(tenant, task)
            if name in holds:
                assert state == original[name]
            else:
                assert state["owner"] == "maintenance" and state["enabled"]
                assert state["next_run_at"] == original[name]["next_run_at"]
                await _move(tenant, task, rollback=True)
        await _refuse_mixed_bootstrap(tenant)
        for name, task in tasks.items():
            state = await _inspect(tenant, task)
            assert state["owner"] == "legacy" and state["enabled"]
            assert state["next_run_at"] == original[name]["next_run_at"]
        for task in sources.values():
            assert not (await _inspect(tenant, task))["enabled"]
        assert await receipts() == before


async def test_read_only_schedule_review(drill, workspace):
    import json

    from app.jobs.recovery_policy import OUTCOME_UNCONFIRMED_PREFIX
    from scripts.inspect_legacy_tasks import schedule_review

    tenant, foreign = [t.id for t in workspace.tenants]
    with workspace.scope():
        await _seed(foreign, "hourly-learn")
        held = await _seed(tenant, "calendar-sync")
        active = await _seed(tenant, "hourly-learn")
        moved = await _seed(tenant)
        await _move(tenant, moved)
        await _seed(tenant, "weekly-reflect")
        await _seed(tenant, "comms-email-sync", payload={"private": "do-not-export"})
        await _seed(tenant, "hourly-collect", is_active=False)
        await _seed(tenant, "daily-analyze")
        async with async_session_maker() as db, db.begin():
            for task, status, error in (
                (held, "failed", OUTCOME_UNCONFIRMED_PREFIX + "do-not-export"),
                (held, "failed", "confirmed"),
                (active, "pending", None),
            ):
                db.add(
                    Job(
                        tenant_id=tenant,
                        agent_task_id=task,
                        job_type=DEFAULT_TASKS["calendar-sync" if task == held else "hourly-learn"][1],
                        run_at=NOW,
                        status=status,
                        error=error,
                    )
                )
        before = await _inspect(tenant, held)
        with pytest.raises(ValueError, match="scope"):
            await schedule_review(foreign)
        report = await schedule_review(tenant)
        assert report == await schedule_review(tenant)
        assert await _inspect(tenant, held) == before
        assert "watermark" not in json.dumps(report) and "do-not-export" not in json.dumps(report)
        assert report["missing"] == sorted(
            {"comms-outbox-dispatch", "planner-reminders-dispatch", "document-approvals-expire"}
        )
        rows = {r["name"]: r for r in report["schedules"]}
        assert rows["calendar-sync"]["unconfirmed"] == 1
        assert rows["hourly-learn"]["unconfirmed"] == 0
        assert {k: v["decision"] for k, v in rows.items()} == {
            "calendar-sync": "hold_unconfirmed",
            "hourly-learn": "hold_in_flight",
            "weekly-reflect": "review_transfer",
            "planner-events-daily": "maintenance",
            "comms-email-sync": "hold_mismatch",
            "daily-analyze": "review_park",
            "hourly-collect": "keep_paused",
        }
        await _move(tenant, moved, rollback=True)


async def test_staged_content_blocks_analysis_park_even_after_review(drill, workspace):
    from app.models import CollectedItem
    from scripts.inspect_legacy_tasks import schedule_review
    from scripts.transfer_system_schedule import park

    tenant, foreign = [t.id for t in workspace.tenants]
    with workspace.scope():
        task = await _seed(tenant, "daily-analyze")
        async with async_session_maker() as db, db.begin():
            db.add(CollectedItem(tenant_id=foreign, source_id=1, content_hash="a" * 64))
        previous = await _inspect(tenant, task)
        assert previous["parkable"]
        async with async_session_maker() as db, db.begin():
            db.add(CollectedItem(tenant_id=tenant, source_id=2, content_hash="b" * 64, analyze_attempts=3))
        with pytest.raises(ValueError, match="schedule changed"):
            async with async_session_maker() as db, db.begin():
                await park(db, tenant, task, previous["watermark"])
        current = await _inspect(tenant, task)
        assert not current["parkable"] and current["enabled"]
        with pytest.raises(ValueError, match="not a parkable"):
            async with async_session_maker() as db, db.begin():
                await park(db, tenant, task, current["watermark"])
        report = await schedule_review(tenant)
        assert report["schedules"][0]["decision"] == "hold_staged"
        assert report["schedules"][0]["staged"] == 1


async def test_review_distinguishes_unseen_admitted_and_drifted_cursor(drill, workspace):
    from app.tasks.cron import resolve_tz
    from app.tasks.maintenance import tick_maintenance
    from scripts.inspect_legacy_tasks import schedule_review

    tenant = workspace.tenants[0].id

    async def evidence():
        return (await schedule_review(tenant))["schedules"][0]["receipt"]

    with workspace.scope():
        task = await _seed(tenant)
        await _move(tenant, task)
        assert await evidence() == "awaiting_first_run"
        async with _exclusive_transfer(tenant, task):
            assert (await tick_maintenance(tenant, NOW, resolve_tz(workspace.tenants[0])))["enqueued"] == 1
        assert await evidence() == "pending"
        async with async_session_maker() as db, db.begin():
            cursor = await _transferred(db, task)
            expected = cursor.next_run_at
            cursor.next_run_at += timedelta(minutes=1)
        assert await evidence() == "occurrence_mismatch"
        async with async_session_maker() as db, db.begin():
            cursor = await _transferred(db, task)
            cursor.next_run_at = expected
            cursor.last_run_at = None
        assert await evidence() == "receipt_mismatch"


@pytest.mark.parametrize("name", ["weekly-reflect", "hourly-learn"])
async def test_memory_catalog_requires_current_scheduler_receipt(drill, workspace, monkeypatch, name):
    from app.core.personal_catalog_context import current_catalog_owner_id
    from app.services.ai.catalog_execution import run_with_job_catalog
    from app.tasks.maintenance import tick_maintenance

    calls = []

    async def handler(payload):
        calls.append(current_catalog_owner_id())
        return "ran"

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant, name)
        await _move(tenant, task)
        async with _exclusive_transfer(tenant, task):
            assert (await tick_maintenance(tenant, NOW, ZONE))["enqueued"] == 1
        async with async_session_maker() as db:
            job_id = (await _transferred(db, task)).last_job_id
        job = await JobManager().claim_job(job_id, now=NOW)
        assert job.agent_task_id is None and job.initiated_by_user_id is None
        skipped = {"status": "skipped", "reason": "task_payer_unavailable"}
        monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
        assert await run_with_job_catalog(job, handler, {}) == skipped
        monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
        with workspace.scope(1):
            assert await run_with_job_catalog(job, handler, {}) == skipped
        assert await run_with_job_catalog(job, handler, {}) == "ran"
        async with async_session_maker() as db, db.begin():
            cursor = await _transferred(db, task)
            cursor.last_job_id = None
        assert await run_with_job_catalog(job, handler, {"agent_task_id": task}) == skipped
        assert calls == [workspace.user.id]


async def test_empty_polls_expire_but_latest_receipt_protects_next_tick(drill, workspace):
    from app.jobs.claim_outcomes import JobClaim
    from app.jobs.lifecycle import cleanup_terminal_job_history
    from app.tasks.maintenance import tick_maintenance

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant, "document-approvals-expire")
        await _move(tenant, task)
        await _seed_minute_queue(workspace, "document-approvals-expire", NOW)
        async with _exclusive_transfer(tenant, task):
            ids = []
            for minute, expired in enumerate((0, 1, 0)):
                now = NOW + timedelta(minutes=minute)
                assert (await tick_maintenance(tenant, now, ZONE))["enqueued"] == 1
                async with async_session_maker() as db:
                    ids.append((await _transferred(db, task)).last_job_id)
                manager = JobManager()
                job = await manager.claim_job(ids[-1], now=now)
                await manager.mark_done(job.id, {"expired": expired}, claim=JobClaim.capture(job))
            async with async_session_maker() as db:
                finished = (await db.get(Job, ids[-1])).finished_at
            assert await cleanup_terminal_job_history(tenant_id=tenant, now=finished + timedelta(minutes=10)) == 1
            async with async_session_maker() as db:
                assert await db.get(Job, ids[0]) is None
                assert await db.get(Job, ids[1]) is not None
            assert await cleanup_terminal_job_history(tenant_id=tenant, now=finished + timedelta(days=2)) == 1
            assert (await tick_maintenance(tenant, NOW + timedelta(days=3), ZONE))["enqueued"] == 1


async def test_new_defaults_have_one_maintenance_owner_under_concurrent_startup(drill, workspace):
    from app.models.scheduling.maintenance import MaintenanceSchedule
    from app.tasks.maintenance import SYSTEM_NAMES, definition_hash, tick_maintenance

    tenant, foreign = [t.id for t in workspace.tenants]
    with workspace.scope():
        with pytest.raises(PermissionError):
            await ensure_default_tasks(foreign)
        await _refuse_mixed_bootstrap(tenant)
        async with without_schedules(seal=True):
            created = await asyncio.gather(ensure_default_tasks(tenant), ensure_default_tasks(tenant))
            assert sorted(created) == [0, len(SYSTEM_NAMES)]
        async with async_session_maker() as db:
            aliases = (await db.scalars(select(AgentTask).where(AgentTask.tenant_id == tenant))).all()
            cursors = (
                await db.scalars(select(MaintenanceSchedule).where(MaintenanceSchedule.tenant_id == tenant))
            ).all()
            assert not aliases and len(cursors) == len(SYSTEM_NAMES)
            assert all(c.id and c.legacy_id is None for c in cursors)
            assert {c.name for c in cursors} == SYSTEM_NAMES
            assert all(c.enabled and c.definition_hash == definition_hash(c.name) for c in cursors)
            due = max(c.next_run_at for c in cursors)
        assert (await tick_tenant(tenant, due, ZONE))["enqueued"] == 0
        for name in SYSTEM_NAMES:
            await _seed_minute_queue(workspace, name, due)
        async with without_schedules(seal=True):
            assert (await tick_maintenance(tenant, due, ZONE))["enqueued"] == len(SYSTEM_NAMES)
            assert (await tick_maintenance(tenant, due, ZONE))["enqueued"] == 0
            assert await ensure_default_tasks(tenant) == 0


async def test_poll_audit_expires_only_after_plan_window_and_job_retirement(drill, workspace):
    from app.jobs.claim_outcomes import JobClaim
    from app.jobs.lifecycle import cleanup_terminal_job_history
    from app.models import Tenant
    from app.tasks.maintenance import tick_maintenance

    tenant = workspace.tenants[0]
    with workspace.scope():
        task = await _seed(tenant.id, "document-approvals-expire")
        await _move(tenant.id, task)
        await _seed_minute_queue(workspace, "document-approvals-expire", NOW)
        async with _exclusive_transfer(tenant.id, task):
            ids = []
            for minute in range(2):
                now = NOW + timedelta(minutes=minute)
                assert (await tick_maintenance(tenant.id, now, ZONE))["enqueued"] == 1
                async with async_session_maker() as db:
                    ids.append((await _transferred(db, task)).last_job_id)
                manager = JobManager()
                job = await manager.claim_job(ids[-1], now=now)
                await manager.mark_done(job.id, {"expired": 0}, claim=JobClaim.capture(job))

            async def admissions():
                async with async_session_maker() as db:
                    return list(
                        await db.scalars(
                            select(ActionAuditEvent.job_id)
                            .where(ActionAuditEvent.tenant_id == tenant.id)
                            .order_by(ActionAuditEvent.id)
                        )
                    )

            current = datetime.now(timezone.utc)
            assert await cleanup_terminal_job_history(now=current + timedelta(minutes=10)) == 1
            assert await admissions() == ids
            later = current + timedelta(days=Tenant.PLAN_LIMITS[tenant.plan]["retention_days"], minutes=1)
            assert await cleanup_terminal_job_history(now=later) == 0
            assert await admissions() == ids[1:]
            assert (await tick_maintenance(tenant.id, later, ZONE))["enqueued"] == 1


async def test_receipt_must_match_the_admitted_job_creation_time(drill, workspace):
    from app.tasks.maintenance import previous_job, tick_maintenance

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant)
        await _move(tenant, task)
        async with _exclusive_transfer(tenant, task):
            assert (await tick_maintenance(tenant, NOW, ZONE))["enqueued"] == 1
        async with async_session_maker() as db, db.begin():
            cursor = await _transferred(db, task)
            job = await previous_job(db, cursor)
            assert job is not None
            job.created_at -= timedelta(seconds=1)
            await db.flush()
            assert await previous_job(db, cursor) is None


@pytest.mark.parametrize("operation", ["set", "add", "create", "update"])
async def test_transferred_alias_cannot_acquire_sources(drill, workspace, vk_sources, operation):
    from app.models import Source
    from app.types import SourceType

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant)
        await _move(tenant, task)
        source = await Source.objects.get(id=vk_sources[0])
        before = await _inspect(tenant, task)
        async with async_session_maker() as db:
            with pytest.raises(ValueError, match="maintenance"):
                await lock_source_owner(db, task)
        refusal = (
            pytest.raises(PermissionError, match="source_lane_ownership_reserved")
            if operation in ("create", "update")
            else pytest.raises(ValueError, match="maintenance")
        )
        with refusal:
            if operation == "set":
                await LegacySourceLinks().set_sources(task, [source.id])
            elif operation == "add":
                await add_schedule_sources(task, [source.id])
            elif operation == "create":
                await Source.objects.create(
                    platform_id=source.platform_id,
                    name="Synthetic lane",
                    external_id="synthetic-lane",
                    source_type=SourceType.SEARCH,
                    owner_task_id=task,
                    params={},
                )
            else:
                await Source.objects.update_by_id(source.id, owner_task_id=task)
        assert await _inspect(tenant, task) == before
        assert (await Source.objects.get(id=source.id)).owner_task_id is None
        await _move(tenant, task, rollback=True)
        assert await add_schedule_sources(task, [source.id]) == 1
        assert await get_schedule_sources(task) == [source.id]


async def test_source_owner_stays_in_workspace_and_supports_normal_lane_changes(drill, workspace, vk_sources):
    from app.models import Source
    from app.types import SourceType

    tenant, foreign = [t.id for t in workspace.tenants]
    with workspace.scope():
        owner = await _seed(tenant, "hourly-collect")
        other = await _seed(foreign, "hourly-collect")
        source = await Source.objects.get(id=vk_sources[0])
        fields = dict(
            platform_id=source.platform_id,
            name="Synthetic lane",
            external_id="synthetic-owner",
            source_type=SourceType.SEARCH,
            params={},
        )
        for candidate in (other, owner):
            with pytest.raises(PermissionError, match="source_lane_ownership_reserved"):
                await Source.objects.create(owner_task_id=candidate, **fields)
            with pytest.raises(PermissionError, match="source_lane_ownership_reserved"):
                await Source.objects.update_by_id(source.id, owner_task_id=candidate)
        async with async_session_maker() as db:
            assert await lock_source_owner(db, other) is None
            assert (await lock_source_owner(db, owner)).id == owner
            assert not await db.scalar(select(Source.id).filter_by(tenant_id=tenant, external_id=fields["external_id"]))
        assert (await Source.objects.get(id=source.id)).owner_task_id is None
        assert await add_schedule_sources(owner, [source.id]) == 1
        assert await get_schedule_sources(owner) == [source.id]


@pytest.mark.parametrize("damage", ["job", "time", "duplicate", "payload"])
async def test_incomplete_maintenance_receipt_blocks_new_tick_and_rollback(drill, workspace, monkeypatch, damage):
    from app.jobs.claim_outcomes import JobClaim
    from app.tasks.maintenance import memory_payer_id, tick_maintenance
    from scripts.inspect_legacy_tasks import schedule_review

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant, "hourly-learn")
        await _move(tenant, task)
        if damage == "duplicate":
            manager = ActionAuditEvent.objects
            original = manager.record_success

            async def duplicate(**kwargs):
                await original(**kwargs)
                return await original(**kwargs)

            monkeypatch.setattr(manager, "record_success", duplicate)
        async with _exclusive_transfer(tenant, task):
            assert (await tick_maintenance(tenant, NOW, ZONE))["enqueued"] == 1
            async with async_session_maker() as db, db.begin():
                cursor = await _transferred(db, task)
                due, job_id = cursor.next_run_at, cursor.last_job_id
                if damage == "job":
                    cursor.last_job_id = None
                elif damage == "time":
                    cursor.last_run_at = None
                elif damage == "payload":
                    (await db.get(Job, job_id)).payload = {"unexpected": True}
            claimed = await JobManager().claim_job(job_id, now=NOW)
            payer_key = await memory_payer_id(claimed)
            await JobManager().mark_done(job_id, {}, claim=JobClaim.capture(claimed))
            attempt = await tick_maintenance(tenant, due, ZONE)
        review = (await schedule_review(tenant))["schedules"][0]
        assert attempt == {"due": 1, "failed": 1, "enqueued": 0}
        assert payer_key is None
        assert review["decision"] == "hold_receipt" and review["receipt"] == "receipt_mismatch"
        with pytest.raises(ValueError, match="schedule busy"):
            await _move(tenant, task, rollback=True)
        async with async_session_maker() as db:
            assert (await _transferred(db, task)).next_run_at == due
            assert not (await db.get(AgentTask, task)).is_active
            assert (await db.scalars(select(Job.id).filter_by(tenant_id=tenant))).one() == job_id


async def test_later_admission_blocks_operator_restore(drill, workspace):
    from app.jobs.claim_outcomes import JobClaim
    from app.tasks.maintenance import tick_maintenance
    from scripts.inspect_legacy_tasks import schedule_review

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant)
        await _move(tenant, task)
        async with _exclusive_transfer(tenant, task):
            assert (await tick_maintenance(tenant, NOW, ZONE))["enqueued"] == 1
        job_id = (await _inspect(tenant, task))["last_job_id"]
        claimed = await JobManager().claim_job(job_id, now=NOW)
        await JobManager().mark_done(job_id, {}, claim=JobClaim.capture(claimed))
        expected = (await _inspect(tenant, task))["watermark"]
        async with async_session_maker() as db, db.begin():
            await ActionAuditEvent.objects.record_success(
                session=db,
                actor_kind="scheduler",
                actor_id="scheduler",
                action="scheduling.task_admit",
                resource_kind="agent_task",
                resource_id=task,
                job_id=job_id,
            )
        review = (await schedule_review(tenant))["schedules"][0]
        assert review["decision"] == "hold_receipt" and review["receipt"] == "receipt_mismatch"
        with pytest.raises(ValueError, match="schedule changed"):
            await _move(tenant, task, rollback=True, expected=expected)
        with pytest.raises(ValueError, match="schedule busy"):
            await _move(tenant, task, rollback=True)
        assert (await _inspect(tenant, task))["owner"] == "maintenance"


async def test_retirement_inventory_distinguishes_cursor_and_effects_without_disclosing_settings(drill, workspace):
    from app.types import AgentActionType, BotTriggerType
    from scripts.inspect_legacy_tasks import inventory

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant)
        await _move(tenant, task)
        special = await _seed(
            tenant,
            "hourly-learn",
            trigger_type=BotTriggerType.KEYWORD_MATCH,
            trigger_config={"keywords": ["private-keyword"]},
            action_type=AgentActionType.COMMENT,
            cooldown_seconds=0,
            rate_limit_per_hour=0,
            dry_run=True,
            launch_key="private-launch",
        )
        partial = await _seed(tenant, "calendar-sync", trigger_config={"orphan": True}, launch_job_id=42)
        rows = {row["id"]: row for row in await inventory(tenant)}
        assert rows[task]["maintenance_cursors"] == 1 and not rows[task]["is_active"]
        assert rows[special]["maintenance_cursors"] == 0
        for flag in (
            "has_trigger",
            "has_trigger_config",
            "has_action",
            "has_rate_limit",
            "has_cooldown",
            "dry_run",
            "has_launch_identity",
        ):
            assert rows[special][flag] is True and rows[task][flag] is False
        assert rows[partial]["has_trigger_config"] and not rows[partial]["has_trigger"]
        assert rows[partial]["has_launch_identity"]
        assert "private-" not in str(rows) and "orphan" not in str(rows)
        await _move(tenant, task, rollback=True)
        assert (await inventory(tenant))[0]["maintenance_cursors"] == 0

        # A missing cursor table does not prove an old migration history.
        # Exercise the real unstamped fixture and restore it before teardown.
        async with async_session_maker() as db, db.begin():
            await db.execute(text("ALTER TABLE t12_drill.maintenance_schedules RENAME TO t85_hold_cursors"))
        try:
            with pytest.raises(DBAPIError) as error:
                await inventory(tenant)
            assert error.value.orig.sqlstate == "42P01"
            assert "t12_drill.alembic_version" in error.value.statement
        finally:
            async with async_session_maker() as db, db.begin():
                await db.execute(text("ALTER TABLE t12_drill.t85_hold_cursors RENAME TO maintenance_schedules"))
        assert (await inventory(tenant))[0]["maintenance_cursors"] == 0
