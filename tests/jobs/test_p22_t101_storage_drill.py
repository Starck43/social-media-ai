"""Prove one canonical path with legacy relations out of reach, then reverse."""

import asyncio
import os
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_engine, async_session_maker, init_db
from app.jobs.dispatcher import _execute_claimed
from app.models.managers.job_manager import JobManager
from app.models.planner.task_run import TaskRun
from app.models.scheduling.job import Job
from app.services import task_run_operations
from app.services.task_launch import launch_published_task
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from tests.jobs.test_p22_t04_run_admission_db import _publish
from tests.shared.maintenance_storage import (
    committed_contraction,
    contract_schedules,
    observe_private_restart,
    observed_sql,
    without_schedules,
)

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize("storage", ["parked", "sealed", "committed"])
async def test_native_run_and_replay_across_storage_reversal(workspace, monkeypatch, storage):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires the disposable socket-only T85 cluster")
    provider = MagicMock(return_value=[(42, 1, "a@example.invalid", "", "S", None, None, None)])
    monkeypatch.setattr(task_run_operations, "_read_folder", provider)
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")
    sealed = storage == "sealed"
    if storage == "committed":
        if not os.environ.get("T101_COMMIT_REHEARSAL"):
            pytest.skip("requires a named disposable clone for committed removal")
        cutover = committed_contraction()
    else:
        cutover = without_schedules(seal=sealed, sources=sealed, scenarios=sealed, launches=sealed)
    async with cutover:
        # Exercise the same bootstrap as the web lifespan on a new connection.
        # Parking tables for a rollback drill is not proof of their removal.
        with observed_sql() as statements:
            if storage == "committed":
                await init_db()
            else:
                with pytest.raises(RuntimeError, match="maintenance guard missing"):
                    await init_db()
        assert not any(
            sql.lstrip().upper().startswith(("CREATE ", "ALTER ", "DROP ", "TRUNCATE ")) for sql in statements
        )
        task, reference, _ = await _publish(workspace)

        async def admit():
            return await launch_published_task(task.id, expected_revision=reference.revision, request_key="t101-native")

        with workspace.scope():
            first, other = await asyncio.gather(admit(), admit())
        assert first.replayed != other.replayed
        assert (first.run_id, first.job_id) == (other.run_id, other.job_id)
        job = await JobManager.claim_job(first.job_id)
        assert job is not None and job.agent_task_id is None
        assert (await _execute_claimed(job))["status"] == "done"
        with workspace.scope():
            before = await task_run_service.get_receipt(first.run_id)
        assert before.status == "done" and before.result["coverage"] == "complete"

        async def attribution():
            async with async_session_maker() as db:
                return (
                    await db.execute(
                        select(TaskRun.principal_id, TaskRun.payer_user_id, Job.initiated_by_user_id, Job.agent_task_id)
                        .join(Job, Job.task_run_id == TaskRun.id)
                        .where(TaskRun.id == first.run_id)
                    )
                ).one()

        with workspace.scope():
            original = await attribution()
            results = await task_run_service.results(first.run_id)
            assert original.principal_id == original.initiated_by_user_id == workspace.user.id
            assert original.agent_task_id is None

        async def verify_replay():
            # A fresh worker cannot rely on the original connection or claim.
            await async_engine.dispose()
            with workspace.scope():
                replay = await admit()
                assert replay.replayed and (replay.run_id, replay.job_id) == (first.run_id, first.job_id)
                assert await task_run_service.get_receipt(first.run_id) == before
                assert await attribution() == original
                assert await task_run_service.results(first.run_id) == results
            with workspace.scope(1), pytest.raises(TaskRunAdmissionError, match="run_unavailable"):
                await task_run_service.get_receipt(first.run_id)
            assert await JobManager.claim_job(first.job_id) is None

        if storage == "committed":
            await observe_private_restart()
            await init_db()
        await verify_replay()
    # An old reader may inspect a restored receipt. This writer build cannot
    # restart against the restored schedule schema.
    with pytest.raises(RuntimeError, match="Schedule retirement required"):
        await init_db()
    await verify_replay()
    if sealed:
        await _probe_physical_reversal(workspace, before)
        await verify_replay()
    provider.assert_called_once()


async def test_removal_retires_routine_dependencies_and_restores_definitions(workspace):
    from scripts.inspect_legacy_tasks import storage_dependencies

    if settings.DB_SCHEMA != "t12_drill" or not os.environ.get("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires a named disposable clone for committed removal")

    async def definitions():
        async with async_session_maker() as db:
            return (
                await db.execute(
                    text(
                        """
                SELECT oid, pg_get_functiondef(oid) FROM pg_proc
                WHERE pronamespace = 't12_drill'::regnamespace
                  AND prosrc ~* 'agent_tasks|agent_task_sources' ORDER BY oid
            """
                    )
                )
            ).all()

    before = await definitions()
    assert len(before) == 4
    async with committed_contraction():
        async with async_session_maker() as db:
            report = await storage_dependencies(db)
            assert report["routine_leads"] == 0
    assert await definitions() == before


async def test_committed_contraction_requires_named_clone_and_empty_store(workspace, monkeypatch):
    if settings.DB_SCHEMA != "t12_drill" or not os.environ.get("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires a named disposable clone for committed removal")
    from app.tasks.maintenance import check_guards
    from tests.shared.legacy_schedules import AgentTask

    with monkeypatch.context() as patch:
        patch.setenv("T101_COMMIT_REHEARSAL", "wrong-name")
        with pytest.raises(RuntimeError, match="named disposable clone"):
            async with committed_contraction():
                pytest.fail("wrong clone")
    async with async_session_maker() as db, db.begin():
        row = AgentTask(
            tenant_id=workspace.tenants[0].id, name="Retained", job_type="learn", cron_expr="@once", is_active=False
        )
        db.add(row)
        await db.flush()
        retained_id = row.id
    try:
        with pytest.raises(RuntimeError, match="expected empty schedule store"):
            async with committed_contraction():
                pytest.fail("nonempty schedule store")
    finally:
        async with async_session_maker() as db, db.begin():
            assert await check_guards(db) is True
            stored = await db.get(AgentTask, retained_id)
            assert stored.name == "Retained"
            await db.delete(stored)

    # Even an interrupted operation must restore the pre-existing ID sequence.
    with pytest.raises(RuntimeError, match="simulated operation failure"):
        async with committed_contraction():
            raise RuntimeError("simulated operation failure")
    async with async_session_maker() as db:
        assert await check_guards(db) is True
        assert (
            await db.scalar(text("SELECT nextval(pg_get_serial_sequence('t12_drill.agent_tasks', 'id'))")) > retained_id
        )


@pytest.mark.parametrize("missing", ["links", "bindings"])
async def test_startup_rejects_partial_removal(workspace, missing):
    from app.core.database import _check_startup_schema
    from scripts.rehearse_task_fence import _check_target

    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires the disposable socket-only T85 cluster")
    async with async_session_maker() as db:
        await _check_target(db)
        point = await db.begin_nested()
        try:
            if missing == "links":
                await db.execute(text("DROP TABLE t12_drill.agent_task_sources RESTRICT"))
                expected = "maintenance guard missing"
            else:
                await contract_schedules(db)
                await db.execute(text("ALTER TABLE t12_drill.task_bindings RENAME TO missing_bindings"))
                expected = "Incomplete schema"
            with pytest.raises(RuntimeError, match=expected):
                await _check_startup_schema(await db.connection())
        finally:
            await point.rollback()
        await _check_startup_schema(await db.connection())


@pytest.mark.parametrize("path", ["preflight", "create_all"])
@pytest.mark.parametrize("missing", ["stores", "links"])
async def test_bootstrap_cannot_recreate_retired_storage(workspace, path, missing):
    from app.models import Base
    from app.services.crud import create_tables
    from app.tasks.maintenance import check_guards
    from scripts.rehearse_task_fence import _check_target
    from scripts.setup_test_db import check_existing_schema

    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires the disposable socket-only T85 cluster")
    async with async_session_maker() as db:
        await _check_target(db)
        point = await db.begin_nested()
        try:
            if missing == "stores":
                await contract_schedules(db)
            else:
                await db.execute(text("DROP TABLE t12_drill.agent_task_sources RESTRICT"))
            conn = await db.connection()
            with observed_sql() as statements, pytest.raises(RuntimeError, match="retired storage"):
                if path == "preflight":
                    await check_existing_schema(conn, Base.metadata, settings.DB_SCHEMA)
                else:
                    await conn.run_sync(create_tables)
            assert not any(
                sql.lstrip().upper().startswith(("CREATE ", "ALTER ", "DROP ", "TRUNCATE ")) for sql in statements
            )
            assert await db.scalar(text("SELECT to_regclass('t12_drill.agent_task_sources') IS NULL"))
            if missing == "stores":
                assert await check_guards(db) is False
        finally:
            await point.rollback()
        assert await check_guards(db) is True
        await check_existing_schema(await db.connection(), Base.metadata, settings.DB_SCHEMA, require_all_tables=True)


async def _probe_physical_reversal(workspace, settled):
    # Keep every probe on the connection holding the transactional DDL locks.
    async with async_session_maker() as db:
        with workspace.scope():
            results = await task_run_service.results(settled.run_id, session=db)
            identity = select(TaskRun.principal_id, TaskRun.payer_user_id).where(TaskRun.id == settled.run_id)
            original = (await db.execute(identity)).one()
            assert original.principal_id == workspace.user.id
            point = await db.begin_nested()
            await contract_schedules(db)
        with workspace.scope(1), pytest.raises(TaskRunAdmissionError, match="run_unavailable"):
            await task_run_service.get_receipt(settled.run_id, session=db)

        with workspace.scope():
            assert await task_run_service.results(settled.run_id, session=db) == results
            assert await task_run_service.get_receipt(settled.run_id, session=db) == settled
            assert (await db.execute(identity)).one() == original

            async def admit(key, revision=settled.revision):
                return await task_run_service.admit_manual(
                    settled.task_id, expected_revision=revision, request_key=key, session=db
                )

            replay = await admit("t101-native")
            assert replay.replayed and (replay.run_id, replay.job_id) == (settled.run_id, settled.job_id)
            with pytest.raises(TaskRunAdmissionError, match="request_key_conflict"):
                await admit("t101-native", settled.revision + 1)
            probe = await admit("t101-probe")
            assert not probe.replayed and probe.status == "pending"
            assert probe.run_id != settled.run_id and probe.job_id != settled.job_id
            job = await db.scalar(select(Job).where(Job.id == probe.job_id))
            assert job.task_run_id == probe.run_id and job.agent_task_id is None
            assert job.initiated_by_user_id == original.principal_id

            await point.rollback()
            assert await db.scalar(select(Job.id).where(Job.id == probe.job_id)) is None
            assert await db.scalar(select(TaskRun.id).where(TaskRun.id == probe.run_id)) is None
            assert (await db.execute(identity)).one() == original
            assert await task_run_service.results(settled.run_id, session=db) == results
            assert await task_run_service.get_receipt(settled.run_id, session=db) == settled


@pytest.mark.parametrize(
    "statements",
    [
        ["CREATE VIEW t12_drill.unreviewed AS SELECT id FROM t12_drill.agent_tasks"],
        ["CREATE TABLE t12_drill.unreviewed (ref integer REFERENCES t12_drill.agent_tasks(id))"],
        ["CREATE TABLE t12_drill.unreviewed (ref t12_drill.agent_task_sources)"],
        [
            "ALTER TABLE t12_drill.jobs DROP CONSTRAINT fk_jobs_agent_task",
            "ALTER TABLE t12_drill.jobs ADD CONSTRAINT fk_jobs_agent_task FOREIGN KEY (agent_task_id) "
            "REFERENCES t12_drill.agent_tasks(id) ON DELETE CASCADE",
        ],
        ["ALTER TABLE t12_drill.agent_task_sources DISABLE TRIGGER guard_task_source_binding"],
        [
            "CREATE FUNCTION t12_drill.unreviewed() RETURNS bigint LANGUAGE SQL AS "
            "'SELECT count(*) FROM t12_drill.agent_task_sources'"
        ],
        ["ALTER TABLE t12_drill.agent_task_sources DROP CONSTRAINT agent_task_sources_source_id_fkey"],
        [
            "ALTER TABLE t12_drill.agent_tasks DROP CONSTRAINT fk_agent_tasks_agent_scenario",
            "ALTER TABLE t12_drill.agent_tasks ADD CONSTRAINT fk_agent_tasks_agent_scenario "
            "FOREIGN KEY (agent_scenario_id) REFERENCES t12_drill.agent_scenarios(id) ON DELETE CASCADE",
        ],
        ["ALTER TABLE t12_drill.agent_tasks ALTER CONSTRAINT schedules_tenant_id_fkey DEFERRABLE INITIALLY DEFERRED"],
        [
            "ALTER TABLE t12_drill.agent_tasks ADD CONSTRAINT unreviewed "
            "FOREIGN KEY (agent_scenario_id) REFERENCES t12_drill.tenants(id)"
        ],
        [
            "CREATE SCHEMA t101_elsewhere",
            "CREATE TABLE t101_elsewhere.social_sources (id integer PRIMARY KEY)",
            "ALTER TABLE t12_drill.agent_task_sources DROP CONSTRAINT agent_task_sources_source_id_fkey",
            "ALTER TABLE t12_drill.agent_task_sources ADD CONSTRAINT agent_task_sources_source_id_fkey "
            "FOREIGN KEY (source_id) REFERENCES t101_elsewhere.social_sources(id) ON DELETE CASCADE",
        ],
        [
            "ALTER TABLE t12_drill.agent_tasks DROP CONSTRAINT schedules_tenant_id_fkey",
            "ALTER TABLE t12_drill.agent_tasks ADD CONSTRAINT schedules_tenant_id_fkey "
            "FOREIGN KEY (tenant_id) REFERENCES t12_drill.tenants(id) ON DELETE CASCADE NOT VALID",
        ],
    ],
    ids=[
        "view",
        "foreign-key",
        "row-type",
        "changed-cascade",
        "disabled-trigger",
        "routine",
        "missing-source",
        "scenario-cascade",
        "deferred-workspace",
        "extra-outbound",
        "foreign-source",
        "unvalidated-workspace",
    ],
)
async def test_catalog_drift_stops_before_contraction(workspace, statements):
    from scripts.inspect_legacy_tasks import storage_dependencies, storage_review
    from scripts.rehearse_task_fence import _check_target

    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires the disposable socket-only T85 cluster")
    async with async_session_maker() as db:
        await _check_target(db)
        before = await storage_review()
        assert before == {
            "stores": 2,
            "foreign_keys": 6,
            "triggers": 4,
            "routine_leads": 4,
            "other_normal_dependencies": 0,
            "catalog_matches": True,
        }
        point = await db.begin_nested()
        for statement in statements:
            await db.execute(text(statement))
        drift = await storage_dependencies(db)
        assert not drift["catalog_matches"]
        assert "unreviewed" not in str(drift)
        with pytest.raises(RuntimeError, match="Schedule storage dependencies changed"):
            await contract_schedules(db)
        assert not await db.scalar(
            text(
                """
            SELECT EXISTS (SELECT FROM pg_constraint WHERE conrelid = 't12_drill.jobs'::regclass
                AND conname = 't101_jobs_without_schedules')
        """
            )
        )
        assert await storage_dependencies(db) == drift
        await point.rollback()
        assert await storage_dependencies(db) == before
