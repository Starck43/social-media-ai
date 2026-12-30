"""T101 private maintenance rehearsal with real admission and synthetic outcomes."""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.claim_outcomes import JobClaim, OutcomeAck
from app.models import Job, MaintenanceSchedule
from app.models.audit.action_audit_event import ActionAuditEvent
from app.models.managers.job_manager import JobManager
from app.tasks.bootstrap import DEFAULT_TASKS, ensure_default_tasks
from app.tasks.cron import next_run_at
from app.tasks.maintenance import check_guards, definition_hash, previous_job, tick_maintenance
from scripts.inspect_legacy_tasks import admission_audit
from scripts.migrations.schedule_commands import ScheduleCommands
from tests.jobs.test_p22_t12_system_schedules import NOW, ZONE, _move, _seed, _transferred
from tests.shared.legacy_admission import LegacyAdmission
from tests.shared.legacy_enqueue import get_due, tick_tenant
from tests.shared.legacy_schedules import AgentTask
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.legacy_task_deletion import delete_legacy_schedule
from tests.shared.maintenance_storage import (
    committed_contraction,
    observe_private_restart,
    observed_schedule_imports,
    observed_sql,
    run_removal_command,
    without_schedules,
)

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize(
    "event,condition",
    [
        ("INSERT OR UPDATE OF status", ""),
        ("INSERT OR UPDATE OF agent_task_id, status", "WHEN (false)"),
    ],
    ids=["missing-column", "never-fires"],
)
async def test_partial_admission_fence_holds_bootstrap_and_dispatch(drill, workspace, event, condition):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant)
        await _move(tenant, task)
        async with async_session_maker() as db, db.begin():
            original = await db.scalar(
                text(
                    """
                SELECT pg_get_triggerdef(oid) FROM pg_trigger
                WHERE tgrelid = 't12_drill.jobs'::regclass AND tgname = 'maintenance_admission_fence'
            """
                )
            )
            await db.execute(
                text(
                    f"""
                CREATE OR REPLACE TRIGGER maintenance_admission_fence BEFORE {event} ON t12_drill.jobs
                FOR EACH ROW {condition} EXECUTE FUNCTION t12_drill.fence_maintenance_schedule()
            """
                )
            )
        try:
            with observed_schedule_imports() as imports:
                stats = await tick_maintenance(tenant, NOW, ZONE)
                with pytest.raises(RuntimeError, match="maintenance guard missing"):
                    await ensure_default_tasks(tenant)
            assert not imports and stats == {"due": 1, "enqueued": 0, "failed": 1}
            async with async_session_maker() as db:
                assert (await _transferred(db, task)).next_run_at == NOW
                assert await db.scalar(select(Job.id).where(Job.tenant_id == tenant)) is None
        finally:
            async with async_session_maker() as db, db.begin():
                await db.execute(text("DROP TRIGGER maintenance_admission_fence ON t12_drill.jobs"))
                await db.execute(text(original))
        # Restoring the trigger alone does not retire the old writer.
        assert await tick_maintenance(tenant, NOW, ZONE) == {"due": 1, "failed": 1, "enqueued": 0}
        async with without_schedules(alias=(tenant, task), seal=True):
            assert (await tick_maintenance(tenant, NOW, ZONE))["enqueued"] == 1


@pytest.mark.parametrize(
    "drift",
    ["foreign", "active", "due", "job", "cron", "payload", "dry_run", "trigger", "hash"],
)
async def test_unverified_transfer_cannot_provision_or_dispatch(drill, workspace, drift):
    tenant, other = (item.id for item in workspace.tenants)
    name = "planner-events-daily"
    changes = {
        "job": {"job_type": "calendar.sync"},
        "cron": {"cron_expr": "0 2 * * *"},
        "payload": {"payload": {"period": "week"}},
        "dry_run": {"dry_run": True},
        "trigger": {"trigger_config": {"threshold": 1}},
    }
    with workspace.scope():
        task = await _seed(
            other if drift == "foreign" else tenant,
            name,
            is_active=drift == "active",
            next_run_at=NOW if drift == "due" else None,
            **changes.get(drift, {}),
        )
        async with async_session_maker() as db, db.begin():
            db.add(
                MaintenanceSchedule(
                    tenant_id=tenant,
                    name=name,
                    legacy_id=task,
                    definition_hash="0" * 64 if drift == "hash" else definition_hash(name),
                    enabled=True,
                    next_run_at=NOW,
                )
            )
        stats = await tick_maintenance(tenant, NOW, ZONE)
        with pytest.raises(RuntimeError, match="Schedule retirement required"):
            await ensure_default_tasks(tenant)
        assert stats == {"due": 1, "failed": 1, "enqueued": 0}
        async with async_session_maker() as db:
            cursor = (await db.scalars(select(MaintenanceSchedule).filter_by(tenant_id=tenant))).one()
            assert cursor.next_run_at == NOW and cursor.last_job_id is None and cursor.last_checked_at is None
            assert await db.scalar(select(Job.id).where(Job.tenant_id == tenant)) is None
            assert await db.scalar(select(ActionAuditEvent.id).where(ActionAuditEvent.tenant_id == tenant)) is None


async def test_native_bootstrap_races_dispatch_through_committed_removal(drill, workspace):
    if not os.environ.get("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires a named disposable clone for committed removal")
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with committed_contraction():
            with observed_schedule_imports(managers=True) as imports, observed_sql() as sql:
                created = await asyncio.gather(ensure_default_tasks(tenant), ensure_default_tasks(tenant))
                assert sorted(created) == [0, len(DEFAULT_TASKS)]
                async with async_session_maker() as db, db.begin():
                    cursor = await db.scalar(
                        select(MaintenanceSchedule).filter_by(tenant_id=tenant, name="planner-events-daily")
                    )
                    cursor.next_run_at = NOW
                created, first, second = await asyncio.gather(
                    ensure_default_tasks(tenant),
                    tick_maintenance(tenant, NOW, ZONE),
                    tick_maintenance(tenant, NOW, ZONE),
                )
                assert created == 0 and first["failed"] == second["failed"] == 0
                assert first["enqueued"] + second["enqueued"] == 1
            assert not imports and all("FROM t12_drill.agent_tasks" not in statement for statement in sql)
            assert await ensure_default_tasks(tenant) == 0
        with pytest.raises(RuntimeError, match="Schedule retirement required"):
            await ensure_default_tasks(tenant)
        async with async_session_maker() as db:
            current = await db.get(MaintenanceSchedule, cursor.id)
            job = (await db.scalars(select(Job).filter_by(tenant_id=tenant))).one()
            assert current.legacy_id is None and job.agent_task_id is None and current.last_job_id == job.id
            assert (await previous_job(db, current)).id == job.id
            due = current.next_run_at
        with observed_schedule_imports(managers=True) as imports:
            assert (await tick_maintenance(tenant, due, ZONE))["enqueued"] == 0
        assert not imports


async def test_native_bootstrap_after_exclusive_switch(drill, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with without_schedules(seal=True):
            counts = await asyncio.gather(ensure_default_tasks(tenant), ensure_default_tasks(tenant))
            assert sorted(counts) == [0, len(DEFAULT_TASKS)]
            async with async_session_maker() as db:
                rows = (
                    await db.scalars(select(MaintenanceSchedule).where(MaintenanceSchedule.tenant_id == tenant))
                ).all()
                assert {row.name for row in rows} == DEFAULT_TASKS.keys()
                assert all(row.legacy_id is None for row in rows)
            assert await tick_tenant(tenant, NOW, ZONE) == {"due": 0, "failed": 0, "enqueued": 0}
            with pytest.raises(DBAPIError, match="t101_jobs_without_schedules"):
                async with async_session_maker() as db, db.begin():
                    db.add(
                        Job(
                            tenant_id=tenant,
                            agent_task_id=123,
                            job_type="calendar.sync",
                            payload={},
                            status="pending",
                            run_at=NOW,
                        )
                    )
            assert await ensure_default_tasks(tenant) == 0
        with pytest.raises(RuntimeError, match="Schedule retirement required"):
            await ensure_default_tasks(tenant)
        async with async_session_maker() as db:
            assert await db.scalar(select(AgentTask.id).where(AgentTask.tenant_id == tenant)) is None


async def test_retired_bootstrap_rechecks_native_definition(drill, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with without_schedules(seal=True):
            assert await ensure_default_tasks(tenant) == len(DEFAULT_TASKS)
            async with async_session_maker() as db, db.begin():
                cursor = await db.scalar(select(MaintenanceSchedule).filter_by(tenant_id=tenant))
                cursor.definition_hash = "0" * 64
            with pytest.raises(RuntimeError, match="Maintenance identity conflict"):
                await ensure_default_tasks(tenant)


@pytest.mark.parametrize("bad_check", ["CHECK (agent_task_id IS NULL) NOT VALID", "CHECK (true)"])
async def test_partial_switch_never_authorizes_bootstrap(drill, workspace, bad_check):
    with workspace.scope():
        async with without_schedules():
            async with async_session_maker() as db:
                await db.execute(
                    text(f"ALTER TABLE t12_drill.jobs ADD CONSTRAINT t101_jobs_without_schedules {bad_check}")
                )
                with pytest.raises(RuntimeError, match="maintenance guard missing"):
                    await check_guards(db)
                await db.rollback()
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await ensure_default_tasks(workspace.tenants[0].id)


async def test_legacy_receipt_and_next_occurrence_survive_reversal(drill, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant)
        await _move(tenant, task)
        async with async_session_maker() as db, db.begin():
            cursor = await _transferred(db, task)
            old = Job(
                tenant_id=tenant,
                job_type="planner.events.daily",
                payload={},
                status="done",
                run_at=NOW - timedelta(days=1),
            )
            db.add(old)
            await db.flush()
            await ActionAuditEvent.objects.record_success(
                session=db,
                actor_kind="scheduler",
                actor_id="scheduler",
                action="scheduling.task_admit",
                resource_kind="agent_task",
                resource_id=task,
                job_id=old.id,
            )
            cursor.legacy_receipt = True
            cursor.last_job_id = old.id
            cursor.last_run_at = old.run_at
        prior = await admission_audit(tenant)
        assert prior["events"] == prior["legacy_cursor_reference"] == prior["detached_job"] == 1
        assert prior["unresolved_schedule"] == prior["job_time_drift"] == 0
        async with without_schedules(alias=(tenant, task), seal=True):
            assert await admission_audit(tenant) == {**prior, "unresolved_schedule": 1}
            assert await ensure_default_tasks(tenant) == len(DEFAULT_TASKS) - 1
            async with async_session_maker() as db:
                assert (await previous_job(db, await _transferred(db, task))).id == old.id
            passes = await asyncio.gather(tick_maintenance(tenant, NOW, ZONE), tick_maintenance(tenant, NOW, ZONE))
            assert sum(row["failed"] for row in passes) == 0
            assert sum(row["enqueued"] for row in passes) == 1
            async with async_session_maker() as db:
                cursor = await _transferred(db, task)
                new = await previous_job(db, cursor, full_history=True)
                assert new.id != old.id and new.agent_task_id is None and not cursor.legacy_receipt
                assert cursor.next_run_at == next_run_at(DEFAULT_TASKS[cursor.name][0], ZONE, after=NOW)
            manager = JobManager()
            claimed = await manager.claim_job(new.id, now=NOW)
            await manager.mark_done(new.id, {"synthetic": True}, claim=JobClaim.capture(claimed))
            assert await ensure_default_tasks(tenant) == 0
        assert await admission_audit(tenant) == {**prior, "legacy_cursor_reference": 0}
        with pytest.raises(RuntimeError, match="Schedule retirement required"):
            await ensure_default_tasks(tenant)
        assert (await tick_maintenance(tenant, NOW, ZONE))["enqueued"] == 0
        async with async_session_maker() as db:
            current = await _transferred(db, task)
            assert current.next_run_at == cursor.next_run_at
            assert (await previous_job(db, current, full_history=True)).id == new.id
            assert (await db.get(Job, old.id)).status == "done"
        await _move(tenant, task, rollback=True)
        async with async_session_maker() as db:
            restored = await db.get(AgentTask, task)
            assert restored.is_active and restored.next_run_at == cursor.next_run_at
            assert (await db.get(Job, new.id)).result == {"synthetic": True}
        assert (await tick_tenant(tenant, NOW, ZONE))["enqueued"] == 0


async def test_missing_legacy_job_cannot_be_treated_as_first_occurrence(drill, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant)
        await _move(tenant, task)
        async with async_session_maker() as db, db.begin():
            cursor = await _transferred(db, task)
            cursor.legacy_receipt = True
        assert await tick_maintenance(tenant, NOW, ZONE) == {"due": 1, "failed": 1, "enqueued": 0}
        with pytest.raises(RuntimeError, match="settled transferred alias"):
            async with without_schedules(alias=(tenant, task), seal=True):
                pytest.fail("Unresolved receipt crossed the switch")
        async with async_session_maker() as db:
            assert (await _transferred(db, task)).next_run_at == NOW
            assert await db.scalar(select(Job.id).where(Job.tenant_id == tenant)) is None


async def test_observed_due_row_cannot_cross_the_storage_switch(drill, workspace):

    tenant = workspace.tenants[0].id
    manager = ScheduleCommands()
    with workspace.scope():
        task_id = await _seed(tenant)
        (observed,) = await get_due(NOW)
        assert observed.id == task_id
        await _move(tenant, task_id)
        args = dict(scheduled=True, expected_next_run_at=observed.next_run_at, now=NOW)
        async with without_schedules(alias=(tenant, task_id), seal=True):
            assert await LegacyAdmission()._admit_task_run(task_id, **args) is None
            assert await LegacyAdmission()._admit_task_run(task_id, **args, _scheduled_digest=True) is None
            assert not hasattr(manager, "record_result")
            async with async_session_maker() as db:
                assert await db.scalar(select(Job.id).where(Job.tenant_id == tenant)) is None
                cursor = await _transferred(db, task_id)
                assert cursor.last_job_id is None
        async with without_schedules(alias=(tenant, task_id)):
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await LegacyAdmission()._admit_task_run(task_id, **args)
        await _move(tenant, task_id, rollback=True)
        results = await asyncio.gather(*(LegacyAdmission()._admit_task_run(task_id, **args) for _ in range(2)))
        assert [r["status"] for r in results if r] == ["enqueued"]
        async with async_session_maker() as db:
            jobs = (await db.scalars(select(Job).where(Job.agent_task_id == task_id))).all()
            assert len(jobs) == 1


async def test_stale_writes_leave_caller_transaction_usable_and_resume_after_rollback(drill, workspace):
    from app.tasks.schedule_storage import ScheduleRetired
    from tests.shared.maintenance_storage import contract_schedules

    values = dict(name="Synthetic task", cron_expr="@once", job_type="digest")
    with workspace.scope():
        async with without_schedules(seal=True):
            with pytest.raises(ScheduleRetired):
                await ScheduleCommands().reject_bulk_update(is_active=False)
            with pytest.raises(ScheduleRetired):
                await ScheduleCommands().reject_bulk_delete(name=values["name"])
        async with without_schedules():
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await ScheduleCommands().reject_create(**values)
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await contract_schedules(db)
            with pytest.raises(ScheduleRetired):
                await ScheduleCommands().reject_create(**values, session=db)
            with pytest.raises(ScheduleRetired):
                await ScheduleCommands().stop(1, is_active=False, session=db)
            with pytest.raises(ScheduleRetired):
                await ScheduleCommands().reject_delete(1, session=db)
            with pytest.raises(ScheduleRetired):
                await ScheduleCommands().reject_bulk_delete(name=values["name"], session=db)
            assert await db.scalar(select(Job.id)) is None
            await point.rollback()
            restored = await create_legacy_schedule(**values, session=db)
            assert await delete_legacy_schedule(restored.id, session=db)
            await db.rollback()


async def test_ordinary_schema_requires_the_complete_contraction(drill, workspace, monkeypatch):
    from app.jobs.operator_policy import _launches_excluded
    from app.services.ai.scenario import _check_scenario_storage
    from app.services.collection.source_deletion import _check_source_storage
    from app.tasks.schedule_storage import ScheduleRetired, legacy_schedules_available, require_schedule_storage
    from tests.shared.maintenance_storage import contract_schedules

    with workspace.scope():
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await contract_schedules(db)
            # Exercise the normal contract without opening a connection outside
            # the disposable cluster. No model SQL while the schema is renamed.
            await db.execute(text("ALTER SCHEMA t12_drill RENAME TO isolated_release"))
            with monkeypatch.context() as patch:
                patch.setattr(settings, "DB_SCHEMA", "isolated_release")
                assert await legacy_schedules_available(db) is False
                assert await _check_source_storage(db, staged=True) is None
                assert await _check_scenario_storage(db) is None
                assert await _launches_excluded(db) is True
                with pytest.raises(ScheduleRetired):
                    await require_schedule_storage(db)
                for statement in (
                    "ALTER TABLE isolated_release.social_sources DROP CONSTRAINT t101_no_owner",
                    "ALTER TABLE isolated_release.jobs DISABLE TRIGGER maintenance_admission_fence",
                    "ALTER TABLE isolated_release.task_billing_payers DISABLE TRIGGER a_t101_retired",
                    "CREATE OR REPLACE TRIGGER a_t101_retired BEFORE INSERT OR UPDATE OF id ON "
                    "isolated_release.social_sources FOR EACH ROW WHEN (NEW.owner_task_id IS NOT NULL) "
                    "EXECUTE FUNCTION isolated_release.t101_refuse_legacy()",
                    "DROP TRIGGER b_t101_receipt ON isolated_release.personal_llm_dispatches",
                    "CREATE TABLE isolated_release.agent_task_sources (id int)",
                    "CREATE TABLE isolated_release.agent_tasks (id int)",
                ):
                    nested = await db.begin_nested()
                    await db.execute(text(statement))
                    with pytest.raises(RuntimeError, match="maintenance guard missing"):
                        await legacy_schedules_available(db)
                    await nested.rollback()
            await point.rollback()
            assert await legacy_schedules_available(db) is True


async def test_ordinary_schema_rejects_parked_tables(drill, workspace, monkeypatch):
    with workspace.scope():
        async with without_schedules(seal=True, sources=True, scenarios=True, launches=True):
            async with async_session_maker() as db:
                await db.execute(text("ALTER SCHEMA t12_drill RENAME TO isolated_release"))
                with monkeypatch.context() as patch:
                    patch.setattr(settings, "DB_SCHEMA", "isolated_release")
                    with pytest.raises(RuntimeError, match="maintenance guard missing"):
                        await check_guards(db)
                await db.rollback()


async def test_system_review_keeps_unverified_alias_on_hold_through_native_settlement(drill, workspace):
    from app.tasks.cron import resolve_tz
    from scripts.inspect_legacy_tasks import schedule_review

    tenant, foreign = (item.id for item in workspace.tenants)
    name = "planner-events-daily"

    async def review():
        report = await schedule_review(tenant)
        assert name not in report["missing"]
        return next(row for row in report["schedules"] if row["name"] == name)

    with workspace.scope():
        task = await _seed(tenant, name)
        await _move(tenant, task)
        before = await review()
        assert before["decision"] == "maintenance" and before["legacy_id"] == task
        async with without_schedules(alias=(tenant, task)):
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await review()
        async with without_schedules(alias=(tenant, task), seal=True):
            with pytest.raises(ValueError, match="invalid scope"):
                await schedule_review(foreign)
            held = await review()
            assert held["decision"] == "hold_mismatch" and held["legacy_id"] is None
            assert held["receipt"] == "awaiting_first_run"
            assert held["next_run_at"] == before["next_run_at"]
            assert (await tick_maintenance(tenant, NOW, resolve_tz(workspace.tenants[0])))["enqueued"] == 1
            assert (await review())["decision"] == "hold_in_flight"
            async with async_session_maker() as db:
                cursor = await _transferred(db, task)
            manager = JobManager()
            claimed = await manager.claim_job(cursor.last_job_id, now=NOW)
            await manager.mark_done(claimed.id, {"synthetic": True}, claim=JobClaim.capture(claimed))
            settled = await review()
            assert settled["receipt"] == "done" and settled["decision"] == "hold_mismatch"
            assert settled["schedule_id"] == cursor.id
            assert settled["legacy_id"] is None
            assert settled["next_run_at"] == cursor.next_run_at.isoformat()
            assert await review() == settled
        restored = await review()
        assert restored["legacy_id"] == task and restored["decision"] == "maintenance"
        assert restored["receipt"] == "done" and restored["next_run_at"] == settled["next_run_at"]
        async with async_session_maker() as db, db.begin():
            (await _transferred(db, task)).next_run_at += timedelta(minutes=1)
        drift = await review()
        assert drift["receipt"] == "occurrence_mismatch" and drift["decision"] == "hold_receipt"


async def test_system_review_keeps_native_cursors_visible_without_aliases(drill, workspace):
    from scripts.inspect_legacy_tasks import schedule_review

    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with without_schedules(seal=True):
            await ensure_default_tasks(tenant)
        before = await schedule_review(tenant)
        assert before["missing"] == [] and len(before["schedules"]) == len(DEFAULT_TASKS)
        assert all(row["legacy_id"] is None and row["decision"] == "maintenance" for row in before["schedules"])
        async with without_schedules(seal=True):
            assert await schedule_review(tenant) == before
        assert await schedule_review(tenant) == before


async def test_admission_audit_keeps_missing_and_conflicting_references(drill, workspace):
    from sqlalchemy import delete

    tenant, other = (item.id for item in workspace.tenants)
    with workspace.scope():
        with pytest.raises(ValueError, match="invalid scope"):
            await admission_audit(other)
        async with without_schedules():
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await admission_audit(tenant)
        own = await _seed(tenant)
        foreign = await _seed(other)
        async with async_session_maker() as db, db.begin():
            job = Job(tenant_id=tenant, agent_task_id=own, job_type="collect", status="done", run_at=NOW)
            alien = Job(tenant_id=other, agent_task_id=foreign, job_type="collect", status="done", run_at=NOW)
            db.add_all([job, alien])
            await db.flush()
            for task_id, job_id in ((own, job.id), (foreign, job.id), (foreign, alien.id)):
                await ActionAuditEvent.objects.record_success(
                    session=db,
                    actor_kind="scheduler",
                    actor_id="scheduler",
                    action="scheduling.task_admit",
                    resource_kind="agent_task",
                    resource_id=task_id,
                    job_id=job_id,
                )
        await ActionAuditEvent.objects.record_unknown(
            actor_kind="scheduler",
            actor_id="scheduler",
            action="scheduling.task_admit",
            resource_kind="agent_task",
            resource_id=own,
            reason_code="launch_unconfirmed",
        )
        before = await admission_audit(tenant)
        assert before == dict(
            events=4,
            unknown_outcome=1,
            unresolved_schedule=2,
            no_job_id=1,
            unresolved_job=1,
            detached_job=0,
            direct_job=1,
            conflicting_job=1,
            job_time_drift=0,
            legacy_cursor_reference=0,
        )
        with workspace.scope(1):
            assert not any((await admission_audit(other)).values())
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(Job).filter_by(id=job.id))
            await db.execute(delete(AgentTask).filter_by(id=own))
        assert await admission_audit(tenant) == {
            **before,
            "unresolved_schedule": 4,
            "unresolved_job": 3,
            "direct_job": 0,
            "conflicting_job": 0,
        }


async def _advance_without_alias(tenant, task, cursor, prior, due, zone):
    async with async_session_maker() as db:
        current = await _transferred(db, task)
        assert current.id == cursor.id and current.legacy_receipt
        assert (await previous_job(db, current, full_history=True)).id == prior.id
    passes = await asyncio.gather(tick_maintenance(tenant, due, zone), tick_maintenance(tenant, due, zone))
    assert sum(result["failed"] for result in passes) == 0
    assert sum(result["enqueued"] for result in passes) == 1
    async with async_session_maker() as db:
        current = await _transferred(db, task)
        new = await previous_job(db, current, full_history=True)
        assert not current.legacy_receipt and new.id != prior.id and new.run_at == due
        assert current.next_run_at == next_run_at(DEFAULT_TASKS[current.name][0], zone, after=due)
    manager = JobManager()
    claimed = await manager.claim_job(new.id, now=due)
    await manager.mark_done(new.id, {"synthetic": True}, claim=JobClaim.capture(claimed))
    return new.id, current.next_run_at


async def _recover_committed_alias(workspace, monkeypatch, reviewed, cursor, job, before):
    from app.tasks.cron import resolve_tz

    tenant, task, watermark = reviewed
    due, zone = cursor.next_run_at, resolve_tz(workspace.tenants[0])
    wrong = (workspace.tenants[1].id, task, watermark)
    with pytest.raises(RuntimeError, match="synthetic planner workspace"):
        async with committed_contraction(reviewed=wrong):
            pytest.fail("unreviewed workspace")
    with pytest.raises(RuntimeError, match="expected empty schedule store"):
        async with committed_contraction():
            pytest.fail("default contraction accepted an alias")
    with monkeypatch.context() as patch:
        patch.delenv("T101_SETTLED_REHEARSAL")
        with pytest.raises(RuntimeError, match="separate opt-in"):
            async with committed_contraction(reviewed=reviewed):
                pytest.fail("missing opt-in")
    async with committed_contraction(reviewed=reviewed):
        assert await admission_audit(tenant) == {**before, "unresolved_schedule": 1}
        new_id, following = await _advance_without_alias(tenant, task, cursor, job, due, zone)
        await observe_private_restart()
        async with async_session_maker() as db:
            current = await _transferred(db, task)
            assert current.id == cursor.id and current.next_run_at == following
            assert (await previous_job(db, current, full_history=True)).id == new_id
            assert (await db.get(Job, new_id)).result == {"synthetic": True}
        assert await tick_maintenance(tenant, due, zone) == {"due": 0, "enqueued": 0, "failed": 0}
    assert await admission_audit(tenant) == {**before, "legacy_cursor_reference": 0}
    async with async_session_maker() as db:
        restored = await db.get(AgentTask, task)
        assert not restored.is_active and restored.next_run_at is None
        current = await _transferred(db, task)
        assert current.id == cursor.id and current.next_run_at == following
        assert (await previous_job(db, current, full_history=True)).id == new_id
    with pytest.raises(ValueError, match="schedule changed"):
        await _move(tenant, task, rollback=True, expected=watermark)
    await _move(tenant, task, rollback=True)
    async with async_session_maker() as db:
        restored = await db.get(AgentTask, task)
        assert restored.is_active and restored.next_run_at == following and restored.last_status == "ok"
        assert await _transferred(db, task) is None
        assert (await db.get(Job, job.id)).status == "done"
        assert (await db.get(Job, new_id)).result == {"synthetic": True}
    assert (await tick_tenant(tenant, due, zone))["enqueued"] == 0
    async with async_session_maker() as db:
        events = await db.execute(
            select(ActionAuditEvent.action, ActionAuditEvent.resource_id, ActionAuditEvent.job_id)
            .where(ActionAuditEvent.tenant_id == tenant, ActionAuditEvent.job_id.in_((job.id, new_id)))
            .order_by(ActionAuditEvent.id)
        )
        assert events.all() == [
            ("scheduling.task_admit", str(task), job.id),
            ("scheduling.maintenance_admit", str(cursor.id), new_id),
        ]


@pytest.mark.parametrize("committed", [False, True], ids=["savepoint", "committed"])
@pytest.mark.parametrize("drift", [None, "watermark", "occurrence", "definition", "extra_alias", "pending"])
async def test_physical_reversal_keeps_the_reviewed_legacy_receipt(drill, workspace, drift, committed, monkeypatch):
    from app.tasks.cron import resolve_tz
    from scripts.rehearse_schedule_removal import rehearse_removal
    from scripts.transfer_system_schedule import inspect_schedule

    if committed and not os.environ.get("T101_SETTLED_REHEARSAL"):
        pytest.skip("requires a separate opt-in for the populated disposable clone")

    tenant = workspace.tenants[0].id
    name = "planner-events-daily"
    zone = resolve_tz(workspace.tenants[0])
    cron, kind, payload = DEFAULT_TASKS[name]
    due = next_run_at(cron, zone, after=NOW)
    with workspace.scope():
        task = await _seed(tenant, name, next_run_at=due)
        await _move(tenant, task)
        async with async_session_maker() as db, db.begin():
            cursor = await _transferred(db, task)
            job = Job(tenant_id=tenant, job_type=kind, payload=payload, status="done", run_at=NOW)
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
            cursor.legacy_receipt = True
            cursor.last_job_id = job.id
            cursor.last_run_at = NOW
            if drift == "occurrence":
                cursor.next_run_at += timedelta(minutes=1)
            if drift == "definition":
                cursor.definition_hash = "0" * 64
            if drift == "pending":
                job.status = "pending"
        if drift == "extra_alias":
            await _seed(workspace.tenants[1].id, name)
        async with async_session_maker() as db:
            watermark = (await inspect_schedule(db, tenant, task))["watermark"]
        before = await admission_audit(tenant)
        assert before["events"] == before["legacy_cursor_reference"] == 1
        if drift:
            if drift == "watermark":
                async with async_session_maker() as db, db.begin():
                    (await _transferred(db, task)).next_run_at += timedelta(minutes=1)
            error, message = {
                "watermark": (ValueError, "schedule changed"),
                "pending": (ValueError, "schedule busy"),
                "extra_alias": (RuntimeError, "Unexpected schedules"),
            }.get(drift, (RuntimeError, "Expected a settled planner alias"))
            with pytest.raises(error, match=message):
                if committed:
                    async with committed_contraction(reviewed=(tenant, task, watermark)):
                        pytest.fail("unverified alias")
                else:
                    await rehearse_removal(reviewed=(tenant, task, watermark))
        elif committed:
            await _recover_committed_alias(workspace, monkeypatch, (tenant, task, watermark), cursor, job, before)
            return
        else:
            assert await rehearse_removal(reviewed=(tenant, task, watermark)) == (cursor.id, job.id, due)
            args = ("--tenant-id", str(tenant), "--task-id", str(task), "--watermark", watermark)
            result = run_removal_command(*args)
            assert result.returncode == 0
            assert json.loads(result.stdout) == {"outcome": "rolled_back", "reviewed_alias": True}
            assert not result.stderr
            with monkeypatch.context() as debug:
                debug.setenv("DEBUG", "true")
                traced = run_removal_command(*args)
            assert traced.returncode == 0
            if traced.stdout != result.stdout or traced.stderr:
                pytest.fail("debug mode polluted the private rehearsal report")
        assert await admission_audit(tenant) == before
        async with async_session_maker() as db:
            assert await check_guards(db)
            assert not (await db.get(AgentTask, task)).is_active
            restored = await _transferred(db, task)
            assert restored.id == cursor.id and restored.last_job_id == job.id
            assert restored.next_run_at == (due + timedelta(minutes=1) if drift in {"watermark", "occurrence"} else due)
        if not drift:
            await _move(tenant, task, rollback=True, expected=watermark)
            async with async_session_maker() as db:
                old = await db.get(AgentTask, task)
                assert old.is_active and old.next_run_at == due and old.last_status == "ok"
                assert await _transferred(db, task) is None
                assert (await db.get(Job, job.id)).status == "done"
            assert await admission_audit(tenant) == {**before, "legacy_cursor_reference": 0}


@pytest.mark.parametrize("cost", [None, 0, 0.12])
async def test_claimed_retry_rejects_late_outcomes_and_keeps_cost(drill, workspace, cost):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant, payload={"deactivate_after_success": True})
        async with async_session_maker() as db, db.begin():
            job = Job(
                tenant_id=tenant,
                job_type="planner.events.daily",
                payload={},
                status="pending",
                run_at=NOW,
                max_attempts=3,
            )
            db.add(job)
            await db.flush()
        manager = JobManager()
        first = JobClaim.capture(await manager.claim_job(job.id, now=NOW))
        before = datetime.now(timezone.utc)
        retry = await manager.mark_failed(job.id, "retry", claim=first)
        assert retry.acknowledgement == OutcomeAck.RETRY
        async with async_session_maker() as db:
            pending = await db.get(Job, job.id)
            assert pending.status == "pending" and pending.result is None
            assert pending.run_at >= before + timedelta(seconds=settings.JOB_RETRY_BACKOFF_SECONDS)
            assert (await db.get(AgentTask, task)).last_status is None
        second = JobClaim.capture(await manager.claim_job(job.id, now=pending.run_at))
        assert second.attempts == first.attempts + 1
        for method, args in ((manager.mark_failed, ("late", False)), (manager.mark_done, ())):
            with pytest.raises(TypeError, match="claim"):
                await method(job.id, *args)
            with pytest.raises(ValueError, match="claim"):
                await method(job.id, *args, claim=None)
            with pytest.raises(ValueError, match="Job ID"):
                await method(job.id + 1, *args, claim=second)
            stale = await method(job.id, *args, claim=first, llm_cost=7)
            assert stale.acknowledgement == OutcomeAck.CLAIM_LOST
        with pytest.raises(ValueError, match="error string"):
            await manager.mark_failed(job.id, None, claim=second)
        metadata = {"status": "failed", "error": "invalid_structured_output"}
        failed = await manager.mark_failed(
            job.id, metadata["error"], False, result=metadata, llm_cost=cost, claim=second
        )
        assert failed.acknowledgement == OutcomeAck.FAILED
        async with async_session_maker() as db:
            stored = await db.get(Job, job.id)
            summary = await db.get(AgentTask, task)
            assert (stored.status, stored.result, stored.llm_cost) == ("failed", metadata, cost)
            assert stored.finished_at is not None and stored.error == metadata["error"]
            assert summary.is_active and summary.next_run_at == NOW
            assert (summary.last_status, summary.last_error, summary.last_run_at) == (None, None, None)


async def test_native_completion_cannot_claim_or_deactivate_a_historical_trial(drill, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await _seed(tenant, payload={"deactivate_after_success": True})
        async with async_session_maker() as db, db.begin():
            job = Job(
                tenant_id=tenant,
                job_type="planner.events.daily",
                payload={},
                status="pending",
                run_at=NOW,
            )
            db.add(job)
            await db.flush()
            linked = Job(
                tenant_id=tenant, agent_task_id=task, job_type=job.job_type, payload={}, status="pending", run_at=NOW
            )
            db.add(linked)
            await db.flush()
        manager = JobManager()
        assert await manager.claim_job(linked.id, now=NOW) is None
        first, other = await asyncio.gather(*(manager.claim_job(job.id, now=NOW) for _ in range(2)))
        assert (first is None) != (other is None)
        claim = JobClaim.capture(first or other)
        done = await manager.mark_done(job.id, {"ok": True}, claim=claim)
        assert done.acknowledgement == OutcomeAck.DONE
        async with async_session_maker() as db, db.begin():
            stored = await db.get(Job, job.id)
            summary = await db.get(AgentTask, task)
            assert stored.status == "done" and stored.result == {"ok": True}
            assert stored.finished_at is not None and (await db.get(Job, linked.id)).attempts == 0
            assert summary.last_status is None and summary.last_run_at is None
            assert summary.is_active and summary.next_run_at == NOW
            await db.delete(stored)
        missing = await manager.mark_failed(job.id, "late", False, claim=claim)
        assert missing.acknowledgement == OutcomeAck.CLAIM_LOST
        async with async_session_maker() as db:
            assert (await db.get(AgentTask, task)).last_status is None


@pytest.mark.parametrize("operation", ["inventory", "inspect", "park", "transfer", "restore"])
async def test_legacy_operator_stops_before_missing_tables(drill, workspace, operation):
    from app.tasks.schedule_storage import ScheduleRetired
    from scripts.inspect_legacy_tasks import inventory, schedule_review
    from scripts.transfer_system_schedule import inspect_schedule, park, transfer

    tenant = workspace.tenants[0].id
    with workspace.scope():

        async def refuse(task, watermark):
            review = await schedule_review(tenant)
            audit = await admission_audit(tenant)
            async with async_session_maker() as db, db.begin():
                with pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
                    if operation == "inventory":
                        await inventory(tenant)
                    elif operation == "inspect":
                        await inspect_schedule(db, tenant, task)
                    elif operation == "park":
                        await park(db, tenant, task, watermark)
                    else:
                        await transfer(db, tenant, task, watermark, rollback=operation == "restore")
                assert await db.scalar(text("SELECT 1")) == 1
            assert await schedule_review(tenant) == review
            assert await admission_audit(tenant) == audit

        if os.environ.get("T101_COMMIT_REHEARSAL"):
            assert await inventory(tenant) == []
            async with committed_contraction():
                await refuse(1, "stale")
            assert await inventory(tenant) == []

        task = await _seed(tenant)
        await _move(tenant, task)
        async with async_session_maker() as db:
            before = await inspect_schedule(db, tenant, task)
        original = await inventory(tenant)
        assert [row["id"] for row in original] == [task]
        async with without_schedules(alias=(tenant, task), seal=True):
            await refuse(task, before["watermark"])
        assert await inventory(tenant) == original
        async with async_session_maker() as db:
            assert await inspect_schedule(db, tenant, task) == before
        await _move(tenant, task, rollback=True, expected=before["watermark"])
        async with async_session_maker() as db:
            assert await _transferred(db, task) is None
            assert (await db.get(AgentTask, task)).is_active


async def test_retired_operator_cli_points_to_live_review(drill, workspace):
    import subprocess
    import sys

    tenant = str(workspace.tenants[0].id)
    env = {**os.environ, "POSTGRES_URL": settings.POSTGRES_URL, "DB_SCHEMA": settings.DB_SCHEMA}
    async with without_schedules(seal=True):
        for module, args in (("inspect_legacy_tasks", []), ("transfer_system_schedule", ["inspect", "--task-id", "1"])):
            result = subprocess.run(
                [sys.executable, "-B", "-m", f"scripts.{module}", "--tenant-id", tenant, *args],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert result.returncode == 1
            assert "--schedule-review" in result.stderr
            assert "Traceback" not in result.stderr and '"schedules"' not in result.stdout
