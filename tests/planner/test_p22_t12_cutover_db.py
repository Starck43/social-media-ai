"""Rehearse the T06 bridge and a bounded writer fence, without changing rollout defaults."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import DBAPIError

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.models import Job
from app.models.planner import LegacyTaskId, Task, TaskBackfillRecord
from app.models.planner.task_decision import TaskDecision
from app.services.planner.canonical_tasks import CreateTask, UpdateTask, task_service
from app.services.planner.legacy_migration import project_legacy_task
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from scripts.backfill_legacy_tasks import legacy_backfill_service
from scripts.migrations.agent_task import agent_task_sources
from scripts.migrations.schedule_commands import ScheduleCommands
from scripts.migrations.schedule_transfer import compatibility_writer
from tests.shared.legacy_schedules import AgentTask
from tests.shared.legacy_task_creation import persist_task_create, seed_legacy_mirror

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _switch_fixture(db, schedule, projection):
    """Promote this one locked, non-recurring fixture. Never alter the application guard."""
    row = await db.get(Task, projection.id, with_for_update=True)
    assert row.tenant_id == schedule.tenant_id and row.recurrence_source == "legacy_agent"
    assert row.series_id == row.id and row.recurrence is None and row.version == projection.version
    assert row.title_encrypted == schedule.name
    template = CreateTask.model_validate(projection.model_dump(include=set(CreateTask.model_fields)))
    row.recurrence_source = "planner"
    row.series_template_encrypted = template.model_dump_json()
    await db.flush()
    edit = UpdateTask(expected_version=projection.version, scope="occurrence", title="Canonical")
    changed = await task_service.update(row.id, edit, session=db)
    schedule.name = changed.title
    await db.flush()
    await compatibility_writer.refresh_agent(db, schedule)


async def test_cutover(workspace):
    tenant = workspace.tenants[0].id
    due = datetime.now(timezone.utc) + timedelta(days=1)
    with workspace.scope():
        native = await task_service.create(CreateTask(title="Private native"))
        async with async_session_maker() as db, db.begin():
            agent = AgentTask(
                tenant_id=tenant,
                name="Original",
                job_type="collect",
                cron_expr="0 8 * * *",
                is_active=True,
                next_run_at=due,
            )
            db.add(agent)
            await db.flush()
            mirror = await seed_legacy_mirror(db, agent, owner_user_id=workspace.user.id)
            for status, offset in (("pending", 0), ("running", 1), ("done", 2)):
                db.add(
                    Job(
                        tenant_id=tenant,
                        agent_task_id=agent.id,
                        job_type="collect",
                        status=status,
                        run_at=due - timedelta(days=offset),
                        result={"count": 3} if status == "done" else None,
                    )
                )
            run = await legacy_backfill_service.start(db, tenant_id=tenant)
        projected = await project_legacy_task(tenant, "agent", agent.id)
        assert projected.title == "Original" and projected.series_id == mirror.id
        # Simulate a pre-fix mirror. Replay must repair it without changing its ID.
        async with async_session_maker() as db, db.begin():
            existing = await db.get(Task, mirror.id)
            existing.series_id = None

        # Independent transaction after the watermark, before replay.
        async with async_session_maker() as writer, writer.begin():
            row = await writer.get(AgentTask, agent.id)
            row.name = "Renamed"
            row.updated_at = datetime.now(timezone.utc)
        async with async_session_maker() as db, db.begin():
            resumed = await legacy_backfill_service.start(db, tenant_id=tenant)
            assert resumed.id == run.id
            report = await legacy_backfill_service.process(db, resumed, limit=1)
            assert report["status"] == "paused"
        async with async_session_maker() as db, db.begin():
            resumed = await legacy_backfill_service.start(db, tenant_id=tenant)
            assert resumed.id == run.id
            report = await legacy_backfill_service.process(db, resumed)
            assert report["status"] == "completed" and report["counts"]["replayed"] == 1
            record = (await db.scalars(select(TaskBackfillRecord).filter_by(tenant_id=tenant, run_id=run.id))).one()
            alias = (await db.scalars(select(LegacyTaskId).filter_by(tenant_id=tenant, legacy_namespace="agent"))).one()
            assert record.legacy_id == agent.id and record.task_id == alias.task_id == mirror.id != native.id
            assert record.source_fingerprint and record.source_fingerprint == alias.source_fingerprint
            assert record.access_fingerprint and record.access_fingerprint == alias.access_fingerprint
            assert alias.details["cron_expr"] == agent.cron_expr and alias.details["next_run_at"] == due.isoformat()

        caught_up = await project_legacy_task(tenant, "agent", agent.id)
        assert caught_up.title == "Renamed" and caught_up.series_id == mirror.id
        with permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")):
            with pytest.raises(PlannerUnavailable):
                await task_service.get(native.id)
        with workspace.scope(1), pytest.raises(PlannerUnavailable):
            await project_legacy_task(workspace.tenants[1].id, "agent", agent.id)

        # Lock only the fixture schedule. A second connection must fail immediately.
        lock = select(AgentTask).filter_by(tenant_id=tenant, id=agent.id).with_for_update(nowait=True)
        async with async_session_maker() as db, db.begin():
            locked = await db.scalar(lock)
            assert locked.name == caught_up.title
            with pytest.raises(DBAPIError) as conflict:
                async with async_session_maker() as writer, writer.begin():
                    await writer.scalar(lock)
            assert conflict.value.orig.sqlstate == "55P03"
            with pytest.raises(PlannerConflict, match="planner_source_unavailable"):
                edit = UpdateTask(expected_version=caught_up.version, scope="occurrence", title="Too soon")
                await task_service.update(mirror.id, edit, session=db)
            trial = await db.begin_nested()
            await _switch_fixture(db, locked, caught_up)
            await trial.rollback()
            await db.refresh(locked)
            restored = await db.get(Task, mirror.id)
            assert restored.recurrence_source == "legacy_agent"
            assert locked.name == (await task_service.get(mirror.id, session=db)).title == "Renamed"
            await _switch_fixture(db, locked, caught_up)
            committed = await task_service.update(
                native.id,
                UpdateTask(expected_version=native.version, scope="occurrence", title="After switch"),
                session=db,
            )
        async with async_session_maker() as db:
            legacy = await db.get(AgentTask, agent.id)
            assert legacy.name == (await project_legacy_task(tenant, "agent", agent.id)).title == "Canonical"
            assert legacy.next_run_at == due and legacy.cron_expr == agent.cron_expr
        # Rebuild from the independent command result after losing the title.
        async with async_session_maker() as db, db.begin():
            row = await db.get(Task, native.id)
            assert row.title_encrypted == committed.title == "After switch"
            row.title_encrypted = "Stale"
        assert (await task_service.get(native.id)).title == "Stale"
        async with async_session_maker() as db, db.begin():
            row = await db.get(Task, native.id, with_for_update=True)
            assert row.version == committed.version
            row.title_encrypted = committed.title
            jobs = (
                await db.scalars(
                    select(Job).filter_by(tenant_id=tenant, agent_task_id=agent.id).order_by(Job.run_at.desc())
                )
            ).all()
            assert [(j.status, j.result) for j in jobs] == [
                ("pending", None),
                ("running", None),
                ("done", {"count": 3}),
            ]
            assert jobs[0].run_at == due
        assert (await task_service.get(native.id)).title == "After switch"


@pytest.mark.skipif(settings.DB_SCHEMA != "t12_drill", reason="requires disposable socket-only t12_drill")
async def test_workspace_fence(workspace, vk_sources):
    from scripts.rehearse_task_fence import freeze, reconcile, rehearsal_guard

    tenant, other = (item.id for item in workspace.tenants)
    async with async_session_maker() as db, db.begin():
        rows = [
            AgentTask(tenant_id=owner, name=name, cron_expr="0 8 * * *", job_type="collect")
            for owner, name in [(tenant, "First"), (tenant, "Second"), (other, "Other")]
        ]
        db.add_all(rows)
        await db.flush()
        mirror = await seed_legacy_mirror(db, rows[0], owner_user_id=workspace.user.id)
    with workspace.scope():
        projection = await task_service.get(mirror.id)
        pending = await task_service.create(CreateTask(title="Review", visibility="workspace"))
    async with async_session_maker() as db, db.begin():
        decision = TaskDecision(
            tenant_id=tenant,
            task_id=pending.id,
            task_version=pending.version,
            reviewer_id=workspace.other_user.id,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            reason="Outstanding approval",
        )
        running = Job(
            tenant_id=tenant,
            agent_task_id=rows[1].id,
            job_type="collect",
            status="running",
            run_at=datetime.now(timezone.utc),
        )
        db.add_all([decision, running])
    async with rehearsal_guard(tenant) as tables:
        assert {
            "tasks",
            "task_bindings",
            "task_runs",
            "jobs",
            "tenant_users",
            "task_decisions",
            "agent_task_sources",
        } <= tables
        async with async_session_maker() as writer, writer.begin():
            await writer.execute(update(AgentTask).filter_by(id=rows[1].id).values(name="In flight"))
            with pytest.raises(DBAPIError) as busy:
                async with async_session_maker() as operator, operator.begin():
                    await freeze(operator, tenant)
            assert busy.value.orig.sqlstate == "55P03"
        async with async_session_maker() as operator, operator.begin():
            await freeze(operator, tenant)

        async def refused(statement, code="55P03"):
            with pytest.raises(DBAPIError) as error:
                async with async_session_maker() as writer, writer.begin():
                    await writer.execute(statement)
            assert error.value.orig.sqlstate == code

        await refused(update(AgentTask).filter_by(id=rows[1].id).values(name="Late"))
        await refused(delete(TaskDecision).filter_by(id=decision.id))
        await refused(update(Job).filter_by(id=running.id).values(status="done"))
        await refused(delete(AgentTask).filter_by(id=rows[1].id))
        await refused(update(AgentTask).filter_by(id=rows[2].id).values(tenant_id=tenant), code="23514")
        await refused(update(Task).filter_by(id=mirror.id).values(version=100))
        await refused(insert(agent_task_sources).values(agent_task_id=rows[1].id, source_id=vk_sources[0]))
        await refused(insert(Job).values(tenant_id=tenant, job_type="collect", run_at=datetime.now(timezone.utc)))
        async with async_session_maker() as writer, writer.begin():
            await writer.execute(update(AgentTask).filter_by(id=rows[2].id).values(name="Independent"))
        with workspace.scope():
            async with async_session_maker() as operator, operator.begin():
                await reconcile(operator, tenant)
                await _switch_fixture(operator, await operator.get(AgentTask, rows[0].id), projection)
        await refused(update(AgentTask).filter_by(id=rows[0].id).values(name="Stale legacy"))
        async with async_session_maker() as db:
            assert (
                (await db.get(AgentTask, rows[0].id)).name
                == (await db.get(Task, mirror.id)).title_encrypted
                == "Canonical"
            )
            assert (await db.get(AgentTask, rows[1].id)).name == "In flight"
            assert (await db.get(AgentTask, rows[2].id)).name == "Independent"
            assert (await db.get(Job, running.id)).status == "running"
            review = await db.get(TaskDecision, decision.id)
            assert review.outcome is None and review.task_version == (await db.get(Task, pending.id)).version
            assert review.reviewer_id == workspace.other_user.id


@pytest.mark.skipif(settings.DB_SCHEMA != "t12_drill", reason="requires disposable socket-only t12_drill")
async def test_durable_pilot(workspace):
    from sqlalchemy import text

    from scripts.rehearse_task_fence import rehearsal_guard
    from scripts.task_cutover import freeze, transition

    tenant = workspace.tenants[0].id

    async def step(action):
        async with async_session_maker() as db, db.begin():
            if action == "freeze":
                await freeze(db, tenant)
            else:
                await transition(db, tenant, action)

    with workspace.scope():
        native = await task_service.create(CreateTask(title="Initial"))
        async with async_session_maker() as db, db.begin():
            legacy = AgentTask(tenant_id=tenant, name="Legacy", cron_expr="0 8 * * *", job_type="collect")
            job = Job(tenant_id=tenant, status="pending", job_type="collect", run_at=datetime.now(timezone.utc))
            db.add_all([job, legacy])
            await db.flush()
            mirror = await seed_legacy_mirror(db, legacy, owner_user_id=workspace.user.id)

        async with rehearsal_guard(tenant):
            await step("freeze")
            with pytest.raises(RuntimeError, match="drain"):
                await step("pilot")
            await step("rollback")
            async with async_session_maker() as db, db.begin():
                await db.execute(update(Job).filter_by(id=job.id).values(status="done"))
            await step("freeze")
            async with async_session_maker() as db, db.begin():
                await db.execute(text("ALTER TABLE t12_drill.jobs DISABLE TRIGGER t12_insert"))
            with pytest.raises(RuntimeError, match="guard inventory"):
                await step("pilot")
            async with async_session_maker() as db, db.begin():
                await db.execute(text("ALTER TABLE t12_drill.jobs ENABLE TRIGGER t12_insert"))
            await step("pilot")
            async with async_session_maker() as db:
                await task_service.update(
                    native.id,
                    UpdateTask(expected_version=native.version, scope="occurrence", title="Aborted"),
                    session=db,
                )
                await db.rollback()
            await step("freeze")
            await step("rollback")

            # A transaction admitted before the new epoch must not write after release.
            async with async_session_maker() as stale, stale.begin():
                await stale.execute(text("SELECT 1"))
                await step("freeze")
                await step("pilot")
                with pytest.raises(DBAPIError) as refused:
                    await stale.execute(update(Task).filter_by(id=native.id).values(version=native.version + 1))
                assert refused.value.orig.sqlstate == "55P03"
            for statement in (
                update(Task).filter_by(id=mirror.id).values(version=2),
                update(Task).filter_by(id=native.id).values(visibility="workspace", version=native.version + 1),
                update(AgentTask).filter_by(id=legacy.id).values(name="late"),
                update(Job).filter_by(id=job.id).values(status="pending"),
            ):
                with pytest.raises(DBAPIError) as refused:
                    async with async_session_maker() as db, db.begin():
                        await db.execute(statement)
                assert refused.value.orig.sqlstate == "55P03"
            edit = UpdateTask(expected_version=native.version, scope="occurrence", title="First")
            first = await task_service.update(native.id, edit)
            changed = await task_service.update(
                native.id,
                UpdateTask(expected_version=first.version, scope="occurrence", title="Latest", description="Preserved"),
            )
            await step("freeze")
            with pytest.raises(RuntimeError, match="forward recovery"):
                await step("rollback")

            # Simulate storage damage under the isolated DDL owner. The new operator
            # has only database state, no copy of either command or service response.
            async def damage(**values):
                async with async_session_maker() as db, db.begin():
                    await db.execute(text("ALTER TABLE t12_drill.tasks DISABLE TRIGGER t12_update"))
                    # Keep the original watermark. A newer timestamp is a different write.
                    await db.execute(update(Task).filter_by(id=native.id).values(updated_at=Task.updated_at, **values))
                    await db.execute(text("ALTER TABLE t12_drill.tasks ENABLE TRIGGER t12_update"))

            await damage(title_encrypted="Stale", description_encrypted=None, version=changed.version + 1)
            for action in ("resume", "repair"):
                with pytest.raises(RuntimeError, match="checkpoint mismatch"):
                    await step(action)
            await damage(version=changed.version)
            with pytest.raises(RuntimeError, match="checkpoint mismatch"):
                await step("resume")
            await step("repair")
            with pytest.raises(DBAPIError):
                await task_service.update(
                    native.id, UpdateTask(expected_version=changed.version, scope="occurrence", title="Still frozen")
                )
            restored = await task_service.get(native.id)
            assert (restored.title, restored.description, restored.version) == ("Latest", "Preserved", changed.version)
            await step("resume")
            assert (
                await task_service.update(
                    native.id, UpdateTask(expected_version=restored.version, scope="occurrence", title="Resumed")
                )
            ).title == "Resumed"


async def test_retirement_inventory_never_treats_unmapped_as_unused(workspace, vk_sources):
    from scripts.inspect_legacy_tasks import inventory

    tenant, other = (item.id for item in workspace.tenants)
    async with async_session_maker() as db, db.begin():
        disabled = AgentTask(
            tenant_id=tenant, name="hourly-collect", cron_expr="0 * * * *", job_type="collect", is_active=False
        )
        mapped = AgentTask(tenant_id=tenant, name="Private", cron_expr="0 9 * * *", job_type="analyze")
        foreign = AgentTask(tenant_id=other, name="Foreign", cron_expr="0 8 * * *", job_type="collect")
        db.add_all([disabled, mapped, foreign])
        await db.flush()
        await seed_legacy_mirror(db, mapped, owner_user_id=workspace.user.id)
        await db.execute(insert(agent_task_sources).values(agent_task_id=disabled.id, source_id=vk_sources[0]))
        db.add(
            Job(
                tenant_id=tenant,
                agent_task_id=disabled.id,
                job_type="collect",
                status="done",
                run_at=datetime.now(timezone.utc),
            )
        )
    before = await inventory(tenant)
    assert [row["id"] for row in before] == [disabled.id, mapped.id]
    first, second = before
    assert first["resolution"] is None and not first["is_active"] and first["bootstrap_name"]
    assert first["source_links"] == first["jobs"] == 1
    assert second["resolution"] == "mapped" and "name" not in second and "payload" not in second
    assert await inventory(tenant) == before


@pytest.mark.skipif(settings.DB_SCHEMA != "t12_drill", reason="requires disposable socket-only t12_drill")
@pytest.mark.parametrize("sealed", [False, True], ids=["damaged", "parked"])
async def test_backfill_source_reader_checks_storage_before_loading_links(workspace, sealed):
    from app.tasks.schedule_storage import ScheduleRetired
    from scripts.migrations.schedule_transfer import _agent_source_ids
    from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql, without_schedules

    with workspace.scope():
        stale = AgentTask(id=13, tenant_id=workspace.tenants[0].id)
        error = ScheduleRetired if sealed else RuntimeError
        reason = "retired_schedule_reference" if sealed else "maintenance guard missing"
        async with without_schedules(seal=sealed, sources=sealed), async_session_maker() as db:
            with observed_schedule_imports() as imports, observed_sql() as sql, pytest.raises(error, match=reason):
                await _agent_source_ids(db, stale)
            assert (
                not imports and sql and all("FROM t12_drill.agent_task_sources" not in statement for statement in sql)
            )
            assert not db.new and not db.dirty and not db.deleted
        async with async_session_maker() as db:
            assert await _agent_source_ids(db, stale) == []


async def test_backfill_refreshes_preloaded_schedule_after_another_writer_commits(workspace):
    from app.services.planner.legacy_migration import _agent_fingerprint

    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            old = AgentTask(tenant_id=tenant, name="Original", job_type="collect", cron_expr="@once", is_active=False)
            db.add(old)
            await db.flush()
            mirror = await seed_legacy_mirror(db, old, owner_user_id=workspace.user.id)
        async with async_session_maker() as reader, reader.begin():
            cached = await reader.get(AgentTask, old.id)
            async with async_session_maker() as writer, writer.begin():
                current = await writer.get(AgentTask, old.id, with_for_update=True)
                current.name = "Changed after preload"
                await writer.flush()
                await compatibility_writer.refresh_agent(writer, current)
            assert cached.name == "Original"
            run = await legacy_backfill_service.start(reader, tenant_id=tenant)
            report = await legacy_backfill_service.process(reader, run)
            assert report["status"] == "completed" and report["agent_cursor"] == old.id
            assert cached.name == current.name
        async with async_session_maker() as db:
            record = (await db.scalars(select(TaskBackfillRecord).filter_by(tenant_id=tenant, run_id=run.id))).one()
            assert record.source_fingerprint == _agent_fingerprint(current)
            assert (await db.get(Task, mirror.id)).title_encrypted == current.name


@pytest.mark.parametrize("namespace", ["planner", "agent"])
async def test_backfill_keeps_newer_mirror_versions_across_cached_reads(workspace, namespace):
    from app.models import PlannerTask

    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            if namespace == "planner":
                old = PlannerTask(
                    tenant_id=tenant,
                    owner_user_id=workspace.user.id,
                    title_encrypted="Original",
                    timezone="UTC",
                    priority="medium",
                    status="todo",
                    version=1,
                    occurrence_key="once",
                    series_template_encrypted="{}",
                )
            else:
                old = AgentTask(
                    tenant_id=tenant, name="Original", job_type="collect", cron_expr="@once", is_active=False
                )
            db.add(old)
            await db.flush()
            run = await legacy_backfill_service.start(db, tenant_id=tenant)
            if namespace == "agent":
                mirror = await seed_legacy_mirror(db, old, owner_user_id=workspace.user.id)
            else:
                mirror = await compatibility_writer.planner(db, old)
        async with async_session_maker() as reader, reader.begin():
            original = await reader.get(type(old), old.id)
            cached = await reader.get(Task, mirror.id)
            async with async_session_maker() as writer, writer.begin():
                source = await writer.get(type(old), old.id, with_for_update=True)
                for title in ("First edit", "Second edit"):
                    if namespace == "agent":
                        source.name = title
                        await writer.flush()
                        target = await compatibility_writer.refresh_agent(writer, source)
                    else:
                        source.title_encrypted = title
                        source.version += 1
                        await writer.flush()
                        target = await compatibility_writer.planner(writer, source)
                assert target.version == 3 and target.title_encrypted == "Second edit"
            assert cached.version == 1 and cached.title_encrypted == "Original"
            resumed = await legacy_backfill_service.start(reader, tenant_id=tenant)
            assert resumed.id == run.id
            report = await legacy_backfill_service.process(reader, resumed)
            assert report["status"] == "completed" and report[f"{namespace}_cursor"] == original.id
            assert cached.version == 3 and cached.title_encrypted == "Second edit"
        async with async_session_maker() as db:
            saved = await db.get(Task, mirror.id)
            assert saved.version == 3 and saved.title_encrypted == "Second edit"
            record = (await db.scalars(select(TaskBackfillRecord).filter_by(tenant_id=tenant, run_id=run.id))).one()
            assert record.task_id == mirror.id and record.outcome == "replayed"


@pytest.mark.skipif(settings.DB_SCHEMA != "t12_drill", reason="requires disposable socket-only t12_drill")
@pytest.mark.parametrize("operation", ["start", "resume", "delete", "link"])
async def test_obsolete_backfill_and_mirror_writes_stop_before_changes(workspace, operation):
    from app.models.planner import TaskBackfillRun, TaskLink
    from app.tasks.schedule_storage import ScheduleRetired
    from tests.shared.maintenance_storage import without_schedules

    tenant = workspace.tenants[0].id
    with workspace.scope():
        unrelated = await task_service.create(CreateTask(title="Unrelated"))
        async with async_session_maker() as db, db.begin():
            stale = AgentTask(
                tenant_id=tenant, name="Issued name", job_type="collect", cron_expr="@once", is_active=False
            )
            db.add(stale)
            await db.flush()
            mirror = await seed_legacy_mirror(db, stale, owner_user_id=workspace.user.id)
            await db.delete(stale)
            if operation == "resume":
                paused = await legacy_backfill_service.start(db, tenant_id=tenant)
                paused.status = "paused"

        async with without_schedules(seal=True, sources=True):
            async with async_session_maker() as db, db.begin():
                if operation == "resume":
                    run = await db.get(TaskBackfillRun, paused.id)
                with pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
                    if operation == "start":
                        await legacy_backfill_service.start(db, tenant_id=tenant)
                    elif operation == "resume":
                        await legacy_backfill_service.process(db, run)
                    elif operation == "delete":
                        await ScheduleCommands().reject_delete(stale.id, session=db)
                    else:
                        await legacy_backfill_service.link_execution(
                            db,
                            tenant_id=tenant,
                            from_task_id=mirror.id,
                            to_task_id=unrelated.id,
                            legacy_id=stale.id,
                            details=None,
                        )
                assert not db.new and not db.dirty and not db.deleted
                assert (await db.get(Task, mirror.id)).deleted_at is None
                assert await db.scalar(select(TaskLink).where(TaskLink.tenant_id == tenant)) is None
                runs = list(await db.scalars(select(TaskBackfillRun).where(TaskBackfillRun.tenant_id == tenant)))
                if operation == "resume":
                    assert runs == [run] and run.status == "paused"
                    assert run.planner_cursor == run.agent_cursor == 0 and run.replay_until is None
                else:
                    assert runs == []
            assert (await project_legacy_task(tenant, "agent", stale.id)).id == mirror.id

        async with async_session_maker() as db, db.begin():
            resumed = await legacy_backfill_service.start(db, tenant_id=tenant)
            if operation == "resume":
                assert resumed.id == paused.id
            assert (await legacy_backfill_service.process(db, resumed))["status"] == "completed"
        assert (await project_legacy_task(tenant, "agent", stale.id)).id == mirror.id


@pytest.mark.skipif(settings.DB_SCHEMA != "t12_drill", reason="requires disposable socket-only t12_drill")
async def test_completed_report_survives_committed_removal(workspace, capsys):
    import json
    import os

    from app.tasks.schedule_storage import ScheduleRetired
    from scripts.backfill_legacy_tasks import _parser, _run
    from tests.shared.maintenance_storage import committed_contraction

    if not os.environ.get("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires a named disposable clone for committed removal")
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            old = AgentTask(
                tenant_id=tenant, name="Issued report", job_type="collect", cron_expr="@once", is_active=False
            )
            db.add(old)
            await db.flush()
            mirror = await seed_legacy_mirror(db, old, owner_user_id=workspace.user.id)
            run = await legacy_backfill_service.start(db, tenant_id=tenant)
            assert (await legacy_backfill_service.process(db, run))["status"] == "completed"
            await db.delete(old)
        existing = _parser().parse_args(["--tenant-id", str(tenant), "--run-id", str(run.id), "--report"])
        start = _parser().parse_args(["--tenant-id", str(tenant), "--once"])

        async def report():
            capsys.readouterr()
            assert await _run(existing) == 0
            summary, record = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
            assert summary == {"run_id": run.id, "status": "completed", "processed": 0, "counts": run.counts}
            assert record["namespace"] == "agent" and record["legacy_id"] == old.id
            assert record["task_id"] == mirror.id and record["outcome"] == "mapped"
            assert record["source_fingerprint"] and record["access_fingerprint"]
            return summary, record

        before = await report()
        async with committed_contraction():
            with pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
                await _run(start)
            assert await report() == before
        assert await report() == before


async def test_delete_attached_agent_retires_only_the_agent_alias(workspace):
    from tests.shared.legacy_task_deletion import delete_legacy_schedule

    tenant = workspace.tenants[0].id
    with workspace.scope():
        card = await task_service.create(CreateTask(title="Keep this title"))
        async with async_session_maker() as db, db.begin():
            old = AgentTask(tenant_id=tenant, name="Attached", job_type="collect", cron_expr="@once", is_active=False)
            db.add(old)
            await db.flush()
            target = await seed_legacy_mirror(db, old, owner_user_id=workspace.user.id, attach_to_task_id=card.id)
            assert target.id == card.id
        async with async_session_maker() as db, db.begin():
            assert await delete_legacy_schedule(old.id, session=db)
            assert await db.get(AgentTask, old.id) is None
        async with async_session_maker() as db:
            mapping = (
                await db.scalars(
                    select(LegacyTaskId).filter_by(tenant_id=tenant, legacy_namespace="agent", legacy_id=old.id)
                )
            ).one()
            assert mapping.task_id is None
            assert mapping.resolution == "unresolved"
            assert mapping.resolution_reason == "legacy_deleted"
            assert mapping.details["deleted"] is True
        assert (await task_service.get(card.id)).title == card.title
        with pytest.raises(PlannerUnavailable):
            await project_legacy_task(tenant, "agent", old.id)


@pytest.mark.parametrize("attached", [False, True], ids=["standalone", "attached"])
async def test_retired_alias_delete_preserves_the_target_and_the_mapping(workspace, attached):
    from app.tasks.schedule_storage import ScheduleRetired

    tenant = workspace.tenants[0].id
    with workspace.scope():
        card = await task_service.create(CreateTask(title="Keep this title")) if attached else None
        async with async_session_maker() as db, db.begin():
            old = AgentTask(tenant_id=tenant, name="Standalone", job_type="collect", cron_expr="@once", is_active=False)
            db.add(old)
            await db.flush()
            target = await seed_legacy_mirror(
                db, old, owner_user_id=workspace.user.id, attach_to_task_id=card.id if card else None
            )
            lookup = select(LegacyTaskId).filter_by(tenant_id=tenant, legacy_namespace="agent", legacy_id=old.id)
            before = (await db.scalars(lookup)).one()
            assert before.details["attached"] is attached and before.task_id == target.id

        async with async_session_maker() as db, db.begin():
            with pytest.raises(ScheduleRetired, match="retired_schedule_delete"):
                await ScheduleCommands().reject_delete(old.id, session=db)
            assert not db.new and not db.dirty and not db.deleted
            # Retain the transfer fence. A denied command must leave the card available to other writers.
            with pytest.raises(DBAPIError) as conflict:
                async with async_session_maker() as other, other.begin():
                    await other.scalar(lookup.with_for_update(nowait=True))
            assert conflict.value.orig.sqlstate == "55P03"
            async with async_session_maker() as other, other.begin():
                assert await other.get(Task, target.id, with_for_update={"nowait": True})
            assert (await db.get(Task, target.id)).deleted_at is None

        async with async_session_maker() as db:
            after = (await db.scalars(lookup)).one()
            assert after.task_id == target.id and after.resolution == "mapped"
            assert after.resolution_reason is None and after.details == before.details
            assert await db.get(AgentTask, old.id)
        assert (await project_legacy_task(tenant, "agent", old.id)).id == target.id


@pytest.mark.parametrize("consumer", ["read", "mirror", "refresh"])
@pytest.mark.parametrize("fault", ["foreign", "float", "overflow", "bypass"])
async def test_migration_source_keys_stop_before_sql(workspace, consumer, fault):
    from app.core.tenant_context import tenant_scope
    from app.services.planner.legacy_migration import LegacyIdentityError
    from scripts.migrations.schedule_transfer import _agent_source_ids
    from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql

    tenant, other = (t.id for t in workspace.tenants)
    selected = {"foreign": other, "float": float(tenant)}.get(fault, tenant)
    stale = AgentTask(tenant_id=tenant, id=2**31 if fault == "overflow" else 1, name="Unverified")
    with (
        tenant_scope(selected, bypass=fault == "bypass"),
        observed_schedule_imports() as imports,
        observed_sql() as sql,
    ):
        async with async_session_maker() as db:
            with pytest.raises(LegacyIdentityError):
                if consumer == "read":
                    await _agent_source_ids(db, stale)
                elif consumer == "mirror":
                    await seed_legacy_mirror(db, stale, owner_user_id=workspace.user.id)
                else:
                    await compatibility_writer.refresh_agent(db, stale)
            assert not sql and not imports and not db.in_transaction()


@pytest.mark.parametrize("consumer", ["mirror", "unresolved", "refresh", "backfill"])
@pytest.mark.parametrize("custody", ["foreign", "detached"])
@pytest.mark.skipif(settings.DB_SCHEMA != "t12_drill", reason="private pre-guard link and rollback")
async def test_invalid_source_endpoint_holds_mirror_before_writes(workspace, vk_sources, consumer, custody):
    from sqlalchemy import text

    from app.models import Source
    from app.services.planner.legacy_migration import LegacyMappingConflict
    from scripts.rehearse_task_fence import _check_target
    from tests.jobs.test_p22_t96_lane_lifetime_db import _lane
    from tests.shared.legacy_source_links import seed_source_links

    tenant, own = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        async with async_session_maker() as db:
            await _check_target(db)
            row = AgentTask(tenant_id=tenant, name="Untrusted selection", job_type="collect", cron_expr="@once")
            db.add(row)
            await db.flush()
            await seed_source_links(db, row.id, [own])
            if consumer == "refresh":
                mirror = await seed_legacy_mirror(db, row, owner_user_id=workspace.user.id)
                row.name = "Must not propagate"
                await db.flush()
            if custody == "foreign":
                await db.execute(
                    text("ALTER TABLE t12_drill.agent_task_sources DISABLE TRIGGER guard_task_source_binding")
                )
                await seed_source_links(db, row.id, [vk_sources[1]])
                await db.execute(
                    text("ALTER TABLE t12_drill.agent_task_sources ENABLE TRIGGER guard_task_source_binding")
                )
            else:
                lane = await _lane(db, workspace, own, owner_task_id=row.id)
                await seed_source_links(db, row.id, [lane])
                await db.execute(update(Source).filter_by(id=lane).values(owner_task_id=None))
            await db.flush()

            async def evidence():
                return [
                    (await db.execute(select(model.__table__).filter_by(tenant_id=tenant))).all()
                    for model in (Task, LegacyTaskId, TaskBackfillRecord)
                ]

            before = await evidence()
            if consumer == "backfill":
                run = await legacy_backfill_service.start(db, tenant_id=tenant)
            with pytest.raises(LegacyMappingConflict, match="schedule_source_unavailable"):
                if consumer == "backfill":
                    await legacy_backfill_service.process(db, run)
                elif consumer == "refresh":
                    await compatibility_writer.refresh_agent(db, row)
                else:
                    owner = workspace.user.id if consumer == "mirror" else None
                    await seed_legacy_mirror(db, row, owner_user_id=owner)
            assert not db.new and await evidence() == before
            if consumer == "backfill":
                assert run.agent_cursor == 0 and not run.counts["agent"]
            if consumer == "refresh":
                assert mirror.title_encrypted == "Untrusted selection"
            await db.rollback()


@pytest.mark.parametrize("mapped", [False, True])
async def test_backfill_uses_one_locked_selection_for_alias_and_record(workspace, vk_sources, mapped):
    from app.models import Source
    from app.services.planner.legacy_migration import _agent_access_fingerprint
    from tests.jobs.test_p22_t96_lane_lifetime_db import _lane
    from tests.shared.legacy_source_links import seed_source_links
    from tests.shared.maintenance_storage import observed_sql

    tenant, own = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        async with async_session_maker() as db:
            row = AgentTask(tenant_id=tenant, name="Ordered", job_type="collect", cron_expr="@once")
            db.add(row)
            await db.flush()
            lane = await _lane(db, workspace, own, owner_task_id=row.id)
            await seed_source_links(db, row.id, [lane, own])
            await db.execute(update(Source).filter_by(id=own).values(is_active=False))
            owner = workspace.user.id if mapped else None
            if mapped:
                await seed_legacy_mirror(db, row, owner_user_id=owner)
            # Cover the ordinary batch and a replay of the same schedule separately.
            run = await legacy_backfill_service.start(
                db, tenant_id=tenant, watermark=row.updated_at - timedelta(days=1)
            )
            ids = sorted([own, lane])
            for replay in (False, True):
                with observed_sql() as sql:
                    result = await legacy_backfill_service.process(db, run, limit=1)
                assert result["processed"] == 1
                assert (run.replay_agent_cursor == row.id) == replay
                queries = [q for q in sql if "FROM t12_drill.agent_task_sources" in q]
                assert len(queries) == 1
                assert "FOR SHARE" in queries[0] and "ORDER BY" in queries[0]
                assert "t12_drill.agent_tasks" not in queries[0]
                alias = (await db.scalars(select(LegacyTaskId).filter_by(tenant_id=tenant, legacy_id=row.id))).one()
                record = (await db.scalars(select(TaskBackfillRecord).filter_by(run_id=run.id))).one()
                assert record.details["source_ids"] == ids
                assert (
                    record.access_fingerprint == alias.access_fingerprint == _agent_access_fingerprint(row, owner, ids)
                )
                assert record.source_fingerprint == alias.source_fingerprint
                assert alias.resolution == ("mapped" if mapped else "unresolved")
                if mapped:
                    assert alias.details["source_ids"] == ids and alias.task_id == record.task_id
                else:
                    assert record.task_id is None and alias.task_id is None
            await db.rollback()


@pytest.mark.parametrize("consumer", ["mirror", "refresh"])
async def test_mirror_rechecks_cached_schedule_after_concurrent_edit(workspace, consumer):
    from app.services.planner.legacy_migration import _agent_fingerprint

    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            row = AgentTask(tenant_id=tenant, name="Initial", job_type="collect", cron_expr="@once")
            db.add(row)
            await db.flush()
            await seed_legacy_mirror(db, row, owner_user_id=workspace.user.id)
        async with async_session_maker() as reader:
            stale = await reader.get(AgentTask, row.id)
            async with async_session_maker() as writer, writer.begin():
                newer = await writer.get(AgentTask, row.id, with_for_update=True)
                newer.name = "New title"
                await writer.flush()
                await compatibility_writer.refresh_agent(writer, newer)
            assert stale.name == "Initial"
            if consumer == "mirror":
                mirror = await seed_legacy_mirror(reader, stale, owner_user_id=workspace.user.id)
            else:
                mirror = await compatibility_writer.refresh_agent(reader, stale)
            alias = (await reader.scalars(select(LegacyTaskId).filter_by(tenant_id=tenant, legacy_id=row.id))).one()
            assert mirror.title_encrypted == stale.name == "New title"
            assert mirror.version == 2 and alias.source_fingerprint == _agent_fingerprint(newer)
            await reader.rollback()


async def test_second_attachment_keeps_execution_link_in_caller_transaction(workspace):
    from app.models.planner import TaskLink

    tenant = workspace.tenants[0].id
    with workspace.scope():
        card = await task_service.create(CreateTask(title="Human work"))
        aliases = select(LegacyTaskId).filter_by(tenant_id=tenant, legacy_namespace="agent")
        links = select(TaskLink).filter_by(tenant_id=tenant, to_task_id=card.id)
        async with async_session_maker() as db:
            await db.begin()
            for name in ("First", "Second"):
                await persist_task_create(
                    db,
                    task_values=dict(name=name, job_type="collect", cron_expr="@once", is_active=False),
                    tenant_id=tenant,
                    attach_to_task_id=card.id,
                )
            first, second = (await db.scalars(aliases.order_by(LegacyTaskId.legacy_id))).all()
            assert first.task_id == card.id and first.details["attached"] is True
            assert second.task_id != card.id and second.details["attached"] is False
            separate = second.task_id
            link = (await db.scalars(links)).one()
            assert link.from_task_id == separate and link.relation == "execution_for"
            assert link.legacy_id == second.legacy_id and link.legacy_namespace == "agent"
            assert (await db.get(Task, separate)).title_encrypted == "Second"
            await db.rollback()
        async with async_session_maker() as db:
            assert await db.scalar(aliases) is None and await db.scalar(links) is None
            assert await db.get(Task, separate) is None
            assert (await db.get(Task, card.id)).title_encrypted == "Human work"
