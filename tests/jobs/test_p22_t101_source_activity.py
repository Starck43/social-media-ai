"""Only unpinned queue entries need the old source links. Progress has its own inline hint."""

from inspect import signature

import pytest

from app.core.database import async_session_maker
from app.jobs.source_activity import job_source_ids
from app.models import Job
from app.models.managers.job_manager import JobManager
from tests.jobs.test_p22_t12_system_schedules import NOW
from tests.shared.legacy_source_links import seed_source_links
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import (
    contract_schedules,
    observed_schedule_imports,
    observed_sql,
    without_schedules,
)

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _issued(db, name, *, links=(), payload=None, job=None, kind="collect"):
    row = await create_legacy_schedule(name=name, cron_expr="@once", job_type=kind, payload=payload or {}, session=db)
    await seed_source_links(db, row.id, list(links))
    item = Job(
        tenant_id=row.tenant_id, agent_task_id=row.id, job_type=kind, payload=job or {}, status="pending", run_at=NOW
    )
    db.add(item)
    await db.flush()
    return row.id, item.id


async def test_queue_has_no_candidate_schedule_or_staging_api(drill):
    assert "task_id" not in signature(JobManager._source_activity_context).parameters
    assert not hasattr(JobManager, "staged_schedules")


@pytest.mark.parametrize("scope", ["all", "selected", "discovery"])
async def test_plan_occupancy_never_loads_a_schedule_or_its_links(drill, workspace, vk_sources, scope):
    source, foreign = vk_sources
    payload = {"task_plan": {"source_scope": scope, "source_ids": [source]}, "source_ids": [source]}
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            await _issued(db, "Pinned", links=[source], job=payload)
        with observed_sql() as statements, observed_schedule_imports() as imports:
            assert await Job.objects.source_activity(source) == {"collect": True, "analyze": False}
            assert not any((await Job.objects.source_activity(foreign)).values())
        assert not imports
        assert not any(
            "FROM t12_drill.agent_tasks" in sql or "JOIN t12_drill.agent_task_sources" in sql for sql in statements
        )
        assert any("pg_trigger" in sql for sql in statements)


@pytest.mark.parametrize("pinned", [True, False])
async def test_native_admission_never_resolves_mutable_issued_links(drill, workspace, vk_sources, pinned):
    local, foreign = vk_sources
    tenant = workspace.tenants[0].id
    # A stale payload may point outside the workspace. An unpinned issued
    # worker can still refresh its links until it drains.
    payload = {"source_ids": [foreign]}
    if pinned:
        payload["task_plan"] = {"source_scope": "selected"}
    with workspace.scope():
        async with async_session_maker() as db:
            _, job_id = await _issued(db, "Draining", links=[local], job=payload)
            with observed_schedule_imports() as imports, observed_sql() as statements:
                assert await JobManager.ordinary_sources_busy(db, tenant, {local}) is (not pinned)
                (await db.get(Job, job_id)).status = "cancelled"
                await db.flush()
                assert not await JobManager.ordinary_sources_busy(db, tenant, {local})
            assert not imports
            assert not any(
                "FROM t12_drill.agent_tasks" in sql or "JOIN t12_drill.agent_task_sources" in sql for sql in statements
            )
            await db.rollback()


async def test_unpinned_readers_project_local_ids_and_refresh_links_without_hydration(drill, workspace, vk_sources):
    local, foreign = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db:
            linked, linked_job = await _issued(db, "Linked", links=[local], job={"source_ids": [foreign]})
            empty, _ = await _issued(db, "All active", kind="analyze")
            with workspace.scope(1):
                other, _ = await _issued(db, "Only foreign", links=[foreign], kind="analyze")
            snapshot = {"task_plan": {"source_scope": "selected"}, "source_ids": [local]}
            pinned, _ = await _issued(db, "Frozen", links=[local], job=snapshot)
            await db.flush()
            db.expunge_all()
            with observed_schedule_imports() as imports, observed_sql() as statements:
                jobs, readers, active = await JobManager._source_activity_context(db, tenant)
            assert not imports
            assert readers == {linked: {local}, empty: set()}
            assert all(j.tenant_id == tenant and j.agent_task_id != other for j in jobs)
            assert pinned not in readers and local in active and foreign not in active
            assert job_source_ids({}, empty, readers, active) == active
            assert job_source_ids(snapshot, pinned, readers, active) == {local}
            assert next(j for j in jobs if j.id == linked_job).agent_task_id == linked
            assert all(isinstance(row, Job) for row in db.identity_map.values())
            reads = [sql for sql in statements if "FROM t12_drill.agent_tasks" in sql]
            assert len(reads) == 1 and "agent_task_sources" in reads[0]
            assert "payload" not in reads[0] and "trigger_config" not in reads[0]
            await seed_source_links(db, empty, [local])
            assert (await JobManager._source_activity_context(db, tenant))[1][empty] == {local}
            await db.rollback()


@pytest.mark.parametrize("malformed", [[], {}])
async def test_invalid_plan_scope_does_not_mask_a_busy_source(drill, workspace, vk_sources, malformed):
    source, foreign = vk_sources
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            # Admission can stop on the first conflicting job. Parsing the
            # whole queue up front must tolerate non-string JSON in later jobs.
            await _issued(db, "First", links=[source])
            await _issued(
                db,
                "Unrecognized",
                kind="analyze",
                links=[source],
                job={"task_plan": {"source_scope": malformed}, "source_ids": [foreign]},
            )
        assert await Job.objects.source_activity(source) == {"collect": True, "analyze": True}
        assert not any((await Job.objects.source_activity(foreign)).values())


@pytest.mark.parametrize(
    "stored,queued,expected",
    [
        ({}, True, True),
        ({"analyze_inline": None}, True, False),
        ({"analyze_inline": True}, False, True),
        ({"analyze_inline": False}, True, False),
    ],
)
async def test_progress_preserves_inline_precedence_without_worker_inputs(
    drill, workspace, vk_sources, stored, queued, expected
):
    source, _ = vk_sources
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            _, job_id = await _issued(
                db,
                "Progress",
                payload=stored,
                job={"task_plan": {"source_scope": "all"}, "source_ids": [source], "analyze_inline": queued},
            )
        with observed_sql() as statements:
            rows = await Job.objects.source_progress_jobs(source)
        assert [(row.id, row._analysis_inline) for row in rows] == [(job_id, expected)]
        reads = [sql for sql in statements if "FROM t12_drill.agent_tasks" in sql]
        assert len(reads) == 1 and "trigger_config" not in reads[0] and "agent_task_sources" not in reads[0]
        assert "agent_tasks.payload ->" in reads[0]


async def test_activity_through_parking_drop_and_handback(drill, workspace, vk_sources):
    source, _ = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with without_schedules(seal=True, sources=True):
            with observed_schedule_imports() as imports:
                assert not any((await Job.objects.source_activity(source)).values())
                assert await Job.objects.source_progress_jobs(source) == []
        assert not imports
        async with async_session_maker() as db:
            savepoint = await db.begin_nested()
            await contract_schedules(db)
            with observed_schedule_imports() as imports:
                jobs, links, active = await JobManager._source_activity_context(db, tenant)
                assert not jobs and links == {} and source in active
            assert not imports
            await savepoint.rollback()
            task, _ = await _issued(db, "Restored", links=[source])
            assert (await JobManager._source_activity_context(db, tenant))[1] == {task: {source}}
            await db.rollback()


async def test_staged_readers_share_one_guard_and_hold_detached_jobs(drill, workspace, vk_sources):
    from sqlalchemy import text

    from app.core.tenant_context import tenant_scope
    from app.services.collection.source_deletion import SourceDeleteScopeError, verified_source_contraction
    from app.services.collection.staged_consumers import historical_consumers

    tenant = workspace.tenants[0].id
    source = vk_sources[0]

    async def held(db):
        pending = set()
        await historical_consumers(db, source, tenant, {"sample": NOW.date()}, "current", pending, {})
        return pending

    with workspace.scope():
        async with async_session_maker() as db:
            with observed_schedule_imports() as imports:
                assert not await held(db)
            assert imports == ["app.models.scheduling.agent_task"]
            with tenant_scope(tenant, bypass=True), observed_sql() as sql:
                assert await held(db) == {"sample"}
            assert not sql
            point = await db.begin_nested()
            await db.execute(
                text("ALTER TABLE t12_drill.agent_task_sources ADD CONSTRAINT t101_no_links CHECK (false)")
            )
            async with verified_source_contraction(db):
                await contract_schedules(db)
                with observed_schedule_imports() as imports:
                    assert not await held(db)
                    db.add(Job(tenant_id=tenant, job_type="collect", status="pending", run_at=NOW, payload={}))
                    await db.flush()
                    assert await held(db) == {"sample"}
                assert not imports
            # Losing the witness must stop cleanup even with both tables absent.
            with pytest.raises(SourceDeleteScopeError):
                await held(db)
            await point.rollback()
            assert not await held(db)


async def test_pinned_occupancy_respects_the_storage_fence(drill, workspace, vk_sources, monkeypatch):
    from app.models.managers import job_manager
    from app.tasks.schedule_storage import ScheduleRetired

    async def sealed(session):
        raise ScheduleRetired("retired_schedule_reference")

    with workspace.scope(), monkeypatch.context() as patch:
        async with async_session_maker() as db:
            await _issued(db, "Guarded", job={"task_plan": {"source_scope": "selected"}, "source_ids": [vk_sources[0]]})
            patch.setattr(job_manager, "require_schedule_storage", sealed)
            with (
                observed_schedule_imports() as imports,
                pytest.raises(ScheduleRetired, match="retired_schedule_reference"),
            ):
                await JobManager._source_activity_context(db, workspace.tenants[0].id)
            assert not imports
            await db.rollback()
