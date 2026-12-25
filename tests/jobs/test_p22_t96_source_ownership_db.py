"""Private owner transition negative controls: real 0176, never a production migration."""

import pytest
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.database import async_engine, async_session_maker
from app.models import Job, Source
from app.models.collection.collection_seen import CollectionSeen
from app.models.planner import LegacyTaskId, TaskPlanRevision, TaskRun, TaskTrigger
from app.services.collection.planner import query_source_spec
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.legacy_migration import LegacyMappingConflict
from app.services.task_execution_plans import execution_plan_service
from app.types import SourceType
from scripts.migrations.schedule_transfer import _agent_source_ids
from scripts.rehearse_collect_handoff import review
from scripts.rehearse_source_ownership import inspect_lane
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
from tests.planner import test_p22_t85_collect_handoff_db as handoff
from tests.shared.legacy_schedules import AgentTask

drill = handoff.drill
pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def private_chain(drill, vk_sources, monkeypatch):
    # drill already enforces a Unix-only synthetic target. Require real migration
    # lineage too; metadata-created fixtures must not pass as migration evidence.
    async with async_session_maker() as db:
        assert (await db.scalars(text("SELECT version_num FROM t12_drill.alembic_version"))).all() == ["0176"]
    methods = ["wall.get", "groups.getById", "users.get", "newsfeed.search"]
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_GRANTS", methods)
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_SCOPES", {method: [] for method in methods})


async def _search_lane(workspace, source_id, *, schedule_id=None):
    tenant = workspace.tenants[0].id
    async with async_session_maker() as db, db.begin():
        source = await db.get(Source, source_id)
        assert source.tenant_id == tenant
        source.source_type = SourceType.SEARCH
        source.params = {"query": "synthetic"}
        if schedule_id is not None:
            spec = query_source_spec(task_id=schedule_id, platform="vk", query="synthetic")
            source.owner_task_id = schedule_id
            source.params = dict(spec.params)
            source.external_id = spec.external_id
        db.add(CollectionSeen(tenant_id=tenant, source_id=source_id, external_id="synthetic", content_hash="b" * 64))


async def test_mapped_schedule_cannot_reassign_or_release_then_reclaim(private_chain, workspace, vk_sources):
    source_id, _ = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        schedule, args = await handoff._prepare(workspace, source_id)
        await _search_lane(workspace, source_id, schedule_id=schedule)
        target = args["expected_task_id"]
        assert await review(schedule, **args) == {"status": "hold", "reason": "owned_source"}
        async with async_session_maker() as db:
            due = (await db.get(AgentTask, schedule)).next_run_at
            assert due is not None
            where = update(Source).filter_by(tenant_id=tenant, id=source_id)
            for release_first in (False, True):
                with pytest.raises(IntegrityError, match="source lane cannot be reassigned"):
                    async with db.begin_nested():
                        if release_first:
                            await db.execute(where.values(owner_task_id=None, is_active=False))
                        await db.execute(where.values(owner_task_id=None, owner_card_id=target, is_active=False))
        async with async_session_maker() as db:
            src = await db.get(Source, source_id)
            assert src.lane_private and src.is_active and src.owner_task_id == schedule and src.owner_card_id is None
            assert await db.scalar(select(CollectionSeen.id).filter_by(tenant_id=tenant, source_id=source_id))
            legacy = await db.get(AgentTask, schedule)
            assert legacy.is_active and legacy.next_run_at == due and await _agent_source_ids(db, legacy) == [source_id]
            alias = await db.scalar(
                select(LegacyTaskId).filter_by(tenant_id=tenant, legacy_namespace="agent", legacy_id=schedule)
            )
            assert alias.task_id == target and "execution_owner" not in alias.details
            for model in (TaskPlanRevision, TaskTrigger, TaskRun, Job):
                assert not await db.scalar(select(model).filter_by(tenant_id=tenant).limit(1))


async def test_owner_card_and_existing_revision_are_not_private_read_consent(private_chain, workspace, vk_sources):
    source_id, _ = vk_sources
    with workspace.scope():
        await _search_lane(workspace, source_id)
        task = await task_service.create(CreateTask(title="Synthetic owner"))
        selection = _vk_collect(source_id)
        # Positive control: same actor, exact revision, same source and VK method.
        saved = await execution_plan_service.publish(task.id, task.version, selection)
        before = await execution_plan_service.load_for_admission(task.id, saved.revision)
        assert [r.selection.resource_id for r in before.resources] == [source_id]
        async with async_session_maker() as db, db.begin():
            # One-way classification of a synthetic shared source, not a transfer.
            (await db.get(Source, source_id)).owner_card_id = task.id
        async with async_session_maker() as db:
            lane = await db.get(Source, source_id)
            assert lane.owner_card_id == task.id and lane.lane_private and not lane.is_active
        with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
            await execution_plan_service.preview(task.id, selection)
        with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
            await execution_plan_service.publish(task.id, saved.task_version, selection)
        with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
            await execution_plan_service.load_for_admission(task.id, saved.revision)
        assert await execution_plan_service.get_reference(task.id) == saved
        async with async_session_maker() as db:
            for model in (TaskTrigger, TaskRun, Job):
                assert not await db.scalar(select(model).filter_by(tenant_id=workspace.tenants[0].id).limit(1))


async def _lane_state(tenant, schedule, source_id):
    async with async_session_maker() as db:
        return (
            await db.execute(
                text(
                    "SELECT s.xmin::text AS src, t.xmin::text AS task, t.next_run_at, h.id, h.xmin::text AS seen "
                    "FROM t12_drill.social_sources s JOIN t12_drill.agent_tasks t "
                    "ON t.tenant_id=s.tenant_id AND t.id=s.owner_task_id "
                    "JOIN t12_drill.collection_seen h ON h.tenant_id=s.tenant_id AND h.source_id=s.id "
                    "WHERE s.tenant_id=:tenant AND t.id=:schedule AND s.id=:source AND t.is_active "
                    "AND s.lane_private AND s.is_active AND s.owner_card_id IS NULL"
                ),
                {"tenant": tenant, "schedule": schedule, "source": source_id},
            )
        ).one()


async def test_probe_binds_real_evidence_without_consuming_the_occurrence(
    private_chain, workspace, vk_sources, monkeypatch
):
    source_id, foreign = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        schedule, args = await handoff._prepare(workspace, source_id)
        await _search_lane(workspace, source_id, schedule_id=schedule)
        before = await _lane_state(tenant, schedule, source_id)
        # Observe real PostgreSQL locks, not a stand-in admission function.
        gates, rollbacks, commits, writes = [], [], [], []

        def observe(conn, cursor, statement, params, context, many):
            sql = " ".join(statement.upper().split())
            if "TENANTS" in sql and "FOR NO KEY UPDATE" in sql:
                gates.append(conn.get_transaction())
            if sql.startswith(("INSERT ", "UPDATE ", "DELETE ", "MERGE ")):
                writes.append(sql.split()[0])

        def rollback(conn):
            rollbacks.append(conn.get_transaction())

        def commit(conn):
            commits.append(conn.get_transaction())

        engine = async_engine.sync_engine
        listeners = (("after_cursor_execute", observe), ("rollback", rollback), ("commit", commit))
        for name, listener in listeners:
            event.listen(engine, name, listener)
        try:
            initial = await inspect_lane(schedule, source_id=source_id, **args)
        finally:
            for name, listener in listeners:
                event.remove(engine, name, listener)
        assert len(gates) == 2 and gates[0] is not None and gates[0] is gates[1]
        assert gates[0] in rollbacks and gates[0] not in commits and not writes
        assert await _lane_state(tenant, schedule, source_id) == before
        assert initial.due == before.next_run_at
        assert initial.hold() == {"status": "hold", "reason": "private_resolver_required", "digest": initial.digest}
        assert initial.principal_id == workspace.user.id and initial.tenant_id == tenant
        assert initial.task_id == args["expected_task_id"] and initial.billing_version == 1
        assert await inspect_lane(schedule, source_id=source_id, **args) == initial
        with pytest.raises(LegacyMappingConflict, match="mapping_drift"):
            await inspect_lane(schedule, source_id=foreign, **args)
        with pytest.raises(LegacyMappingConflict, match="mapping_drift"):
            await inspect_lane(
                schedule, source_id=source_id, **{**args, "expected_version": args["expected_version"] + 1}
            )
        with monkeypatch.context() as context:
            context.setattr(settings, "VK_SERVICE_METHOD_GRANTS", ["wall.get", "groups.getById", "users.get"])
            with pytest.raises(LegacyMappingConflict, match="grant_unavailable"):
                await inspect_lane(schedule, source_id=source_id, **args)
        # Simulate withdrawal after the first pin read. A cached or single
        # validation would incorrectly return the original evidence.
        with monkeypatch.context() as context:

            def withdraw(conn, cursor, statement, params, execution, many):
                if "t12_drill.collection_candidates" in statement:
                    context.setattr(settings, "VK_SERVICE_METHOD_GRANTS", ["wall.get", "groups.getById", "users.get"])

            event.listen(engine, "after_cursor_execute", withdraw)
            try:
                with pytest.raises(LegacyMappingConflict, match="grant_unavailable"):
                    await inspect_lane(schedule, source_id=source_id, **args)
            finally:
                event.remove(engine, "after_cursor_execute", withdraw)
        assert await _lane_state(tenant, schedule, source_id) == before
        async with async_session_maker() as db, db.begin():
            db.add(CollectionSeen(tenant_id=tenant, source_id=source_id, external_id="later", content_hash="c" * 64))
        changed = await inspect_lane(schedule, source_id=source_id, **args)
        assert changed.hold(initial.digest) == {"status": "hold", "reason": "evidence_drift"}
        assert changed.due == initial.due
        async with async_session_maker() as db, db.begin():
            (await db.get(Source, source_id)).params = {"query": "different", "mode": "auto"}
        with pytest.raises(LegacyMappingConflict, match="spec_drift"):
            await inspect_lane(schedule, source_id=source_id, **args)
        assert await review(schedule, **args) == {"status": "hold", "reason": "owned_source"}
        async with async_session_maker() as db:
            assert (await db.get(Source, source_id)).owner_task_id == schedule
            for model in (TaskPlanRevision, TaskTrigger, TaskRun, Job):
                assert not await db.scalar(select(model).filter_by(tenant_id=tenant).limit(1))
    with workspace.scope(1), pytest.raises(LegacyMappingConflict, match="standalone_required"):
        await inspect_lane(schedule, source_id=source_id, **args)
