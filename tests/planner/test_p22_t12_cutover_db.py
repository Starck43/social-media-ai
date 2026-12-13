"""Rehearse the T06 bridge and a bounded writer fence, without changing rollout defaults."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.models import AgentTask, Job
from app.models.planner import LegacyTaskId, Task, TaskBackfillRecord
from app.services.planner.canonical_tasks import CreateTask, UpdateTask, task_service
from app.services.planner.legacy_migration import compatibility_writer, legacy_backfill_service, project_legacy_task
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable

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
            mirror = await compatibility_writer.agent(db, agent, owner_user_id=workspace.user.id)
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
