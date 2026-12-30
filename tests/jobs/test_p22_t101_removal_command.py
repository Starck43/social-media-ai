"""The private removal command must not commit, authorize a switch or print fixture data."""

import json

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models.notifications.morning_brief import MorningBriefWriter
from app.models.planner import LegacyTaskId
from app.tasks.maintenance import check_guards
from scripts.inspect_legacy_tasks import storage_review
from tests.jobs.test_p22_t12_system_schedules import NOW
from tests.shared.maintenance_storage import contract_schedules, observed_sql, run_removal_command

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_empty_rehearsal_proves_real_drop_and_restore(drill):
    from scripts.rehearse_schedule_removal import rehearse_removal

    before = await storage_review()
    assert before["catalog_matches"]
    with observed_sql() as sql:
        assert await rehearse_removal() is None
    drops = [q for q in sql if q.startswith("DROP TABLE")]
    assert drops == [
        "DROP TABLE t12_drill.agent_task_sources RESTRICT",
        "DROP TABLE t12_drill.agent_tasks RESTRICT",
    ]
    assert any(q.startswith("ROLLBACK TO SAVEPOINT") for q in sql[sql.index(drops[-1]) + 1 :])
    assert await storage_review() == before
    result = run_removal_command()
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"outcome": "rolled_back", "reviewed_alias": False}
    assert await storage_review() == before


async def test_command_rejects_other_targets_partial_pins_and_commit(drill):
    wrong_target = run_removal_command(schema="not_a_drill")
    assert wrong_target.returncode == 1 and "rehearsal refused" in wrong_target.stderr
    partial = run_removal_command("--tenant-id", "1")
    commit = run_removal_command("--commit")
    assert partial.returncode == commit.returncode == 2
    for result in (wrong_target, partial, commit):
        assert result.returncode != 0 and not result.stdout
        assert "Traceback" not in result.stderr and "postgresql" not in result.stderr
    assert (await storage_review())["catalog_matches"]


async def test_debug_rejection_prints_no_sql_or_identity(drill, workspace, monkeypatch):
    monkeypatch.setenv("DEBUG", "true")
    result = run_removal_command(
        "--tenant-id", str(workspace.tenants[0].id), "--task-id", "2147483001", "--watermark", "a" * 64
    )
    assert result.returncode == 1
    if (
        result.stdout
        or result.stderr != "Schedule removal rehearsal refused. Check the private target and dependencies.\n"
    ):
        pytest.fail("debug mode disclosed private refusal details")


async def test_old_parking_schema_refuses_even_empty_physical_removal(drill):
    async with async_session_maker() as db:
        point = await db.begin_nested()
        await db.execute(text("CREATE SCHEMA t101_hold"))
        with observed_sql() as sql, pytest.raises(RuntimeError, match="unexpected parked schedule store"):
            await contract_schedules(db)
        assert not any(q.startswith(("ALTER TABLE", "DROP TABLE")) for q in sql)
        assert await check_guards(db) is True
        await point.rollback()


@pytest.mark.parametrize("reference", ["alias", "brief"])
async def test_non_fk_reference_in_another_workspace_stops_before_ddl(drill, workspace, reference):
    from scripts.rehearse_schedule_removal import rehearse_removal

    other = workspace.tenants[1].id
    if reference == "alias":
        row = LegacyTaskId(tenant_id=other, legacy_namespace="agent", legacy_id=37, resolution="unresolved")
    else:
        row = MorningBriefWriter(
            tenant_id=other,
            user_id=workspace.user.id,
            alias_id=37,
            settings_id=8,
            settings_revision=1,
            definition_hash="a" * 64,
            original_due_at=NOW,
            writer="hold",
            generation=1,
        )
    async with async_session_maker() as db, db.begin():
        db.add(row)
    try:
        with (
            workspace.scope(),
            observed_sql() as sql,
            pytest.raises(RuntimeError, match="unreviewed schedule references"),
        ):
            await rehearse_removal()
        assert not any(q.startswith(("ALTER TABLE", "DROP TABLE")) for q in sql)
        async with async_session_maker() as db:
            assert await db.scalar(select(type(row).tenant_id).filter_by(tenant_id=other)) == other
            assert await check_guards(db) is True
        if reference == "brief":
            # The hold must survive until the synthetic workspace itself is deleted.
            with pytest.raises(DBAPIError, match="Brief writer tombstone must remain for its workspace"):
                async with async_session_maker() as db, db.begin():
                    await db.delete(row)
                    await db.flush()
            async with async_session_maker() as db:
                assert await db.scalar(select(MorningBriefWriter.writer).filter_by(tenant_id=other)) == "hold"
    finally:
        if reference == "alias":
            async with async_session_maker() as db, db.begin():
                await db.delete(row)


async def test_scope_is_checked_before_touching_any_store(drill, workspace):
    from scripts.rehearse_schedule_removal import rehearse_removal

    pins = (workspace.tenants[0].id, 1, "1" * 64)
    for scope in (workspace.scope(1), tenant_scope(bypass=True)):
        with scope, observed_sql() as sql, pytest.raises(ValueError, match="invalid scope"):
            await rehearse_removal(reviewed=pins)
        assert not sql


async def test_late_ddl_failure_rolls_back_seals_and_never_reports_success(drill):
    from scripts.rehearse_schedule_removal import rehearse_removal

    # A preexisting function collides only after the five FK replacements.
    async with async_session_maker() as db, db.begin():
        await db.execute(
            text(
                """
            CREATE FUNCTION t12_drill.t101_refuse_legacy() RETURNS trigger LANGUAGE plpgsql
            AS $$ BEGIN RETURN NEW; END $$
        """
            )
        )
    try:
        before = await storage_review()
        assert before["catalog_matches"]
        with observed_sql() as sql, pytest.raises(DBAPIError) as error:
            await rehearse_removal()
        assert error.value.orig.sqlstate == "42723"
        assert len([q for q in sql if q.startswith("ALTER TABLE")]) == 5
        assert not any(q.startswith("DROP TABLE") for q in sql)
        result = run_removal_command()
        assert result.returncode == 1 and not result.stdout
        assert "t101_refuse_legacy" not in result.stderr and "Traceback" not in result.stderr
        assert await storage_review() == before
    finally:
        async with async_session_maker() as db, db.begin():
            await db.execute(text("DROP FUNCTION t12_drill.t101_refuse_legacy() RESTRICT"))


@pytest.mark.parametrize("status", ["pending", "running"])
async def test_undrained_detached_job_stops_removal_before_ddl(drill, workspace, status):
    from app.models import Job
    from scripts.rehearse_schedule_removal import rehearse_removal

    async with async_session_maker() as db, db.begin():
        db.add(Job(tenant_id=workspace.tenants[1].id, job_type="collect", status=status, run_at=NOW))
    with workspace.scope(), observed_sql() as sql, pytest.raises(RuntimeError, match="undrained"):
        await rehearse_removal()
    assert not any(q.startswith(("ALTER TABLE", "DROP TABLE")) for q in sql)


async def test_execution_holds_survive_queue_pruning_and_do_not_expose_foreign_runs(drill, workspace):
    from app.jobs.recovery_policy import OUTCOME_UNCONFIRMED_PREFIX
    from app.models import Job
    from app.models.planner import TaskRun
    from app.services.task_run_admission import task_run_service
    from scripts.inspect_legacy_tasks import execution_audit
    from scripts.rehearse_schedule_removal import rehearse_removal
    from tests.jobs.test_p22_t04_run_admission_db import _publish

    tenant, other = [row.id for row in workspace.tenants]
    empty = dict(open_jobs=0, unconfirmed_jobs=0, open_runs=0, unknown_runs=0)
    task, ref, _ = await _publish(workspace)
    with workspace.scope():
        with pytest.raises(ValueError, match="invalid scope"):
            await execution_audit(other)
        receipt = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="hold")
        assert await execution_audit(tenant) == {**empty, "open_jobs": 1, "open_runs": 1}
        async with async_session_maker() as db, db.begin():
            job = await db.get(Job, receipt.job_id)
            job.status = "failed"
            job.error = OUTCOME_UNCONFIRMED_PREFIX + "private fixture"
            (await db.get(TaskRun, receipt.run_id)).status = "unknown"
        assert await execution_audit(tenant) == {**empty, "unconfirmed_jobs": 1, "unknown_runs": 1}
        async with async_session_maker() as db, db.begin():
            await db.delete(await db.get(Job, receipt.job_id))
        assert await execution_audit(tenant) == {**empty, "unknown_runs": 1}
    with workspace.scope(1):
        assert await execution_audit(other) == empty
        with observed_sql() as sql, pytest.raises(RuntimeError, match="undrained"):
            await rehearse_removal()
        assert not any(q.startswith(("ALTER TABLE", "DROP TABLE")) for q in sql)


@pytest.mark.parametrize("status", ["unknown", "cancelled"])
async def test_rollback_preserves_finished_native_holds_only_with_matching_evidence(drill, workspace, status):
    from app.jobs.recovery_policy import OPERATOR_CANCELLED_ERROR, OUTCOME_UNCONFIRMED_PREFIX
    from app.models import Job
    from app.models.planner import TaskRun
    from app.services.task_run_admission import task_run_service
    from scripts.inspect_legacy_tasks import execution_audit
    from scripts.rehearse_schedule_removal import rehearse_removal
    from tests.jobs.test_p22_t04_run_admission_db import _publish

    task, ref, _ = await _publish(workspace)
    with workspace.scope():
        receipt = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="retain")
        async with async_session_maker() as db, db.begin():
            job = await db.get(Job, receipt.job_id)
            job.status = "failed"
            job.finished_at = job.run_at
            job.error = OPERATOR_CANCELLED_ERROR if status == "cancelled" else OUTCOME_UNCONFIRMED_PREFIX + "fixture"
            run = await db.get(TaskRun, receipt.run_id)
            run.status = status
            inputs = run.admitted_inputs_encrypted
        tenant = workspace.tenants[0].id
        before = await execution_audit(tenant)
        assert before["unconfirmed_jobs"] == 1
        with observed_sql() as sql:
            await rehearse_removal()
        assert "DROP TABLE t12_drill.agent_tasks RESTRICT" in sql
        assert await execution_audit(tenant) == before
        async with async_session_maker() as db, db.begin():
            run = await db.get(TaskRun, receipt.run_id)
            assert run.status == status and run.admitted_inputs_encrypted == inputs
            run.job_id = None
        with observed_sql() as sql, pytest.raises(RuntimeError, match="undrained"):
            await rehearse_removal()
        assert not any(q.startswith(("ALTER TABLE", "DROP TABLE")) for q in sql)


async def test_restored_defaults_require_complete_inventory_before_ddl(drill):
    from scripts.rehearse_schedule_removal import rehearse_restored_defaults

    with observed_sql() as sql, pytest.raises(RuntimeError, match="Unexpected schedules"):
        await rehearse_restored_defaults()
    assert not any(q.startswith(("ALTER TABLE", "DROP TABLE")) for q in sql)
