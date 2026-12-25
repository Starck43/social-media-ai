"""Exercise the same reviewed deletion contracts with the legacy stores parked."""

import pytest
from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.models import Source
from app.services.collection.source_deletion import SourceDeleteScopeError, current_source_reader_keys, delete_source
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.web.sources import _source_hints
from tests.collection import test_p22_t96_source_delete_db as contracts
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
from tests.shared.legacy_task_creation import seed_legacy_mirror
from tests.shared.maintenance_storage import without_schedules

pytest_plugins = ("tests.jobs.test_p22_t97_identity_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize(
    "contract",
    [
        contracts.test_unused_source_confirmation_is_fresh_and_cascades_only_owned_analytics,
        contracts.test_two_current_plans_refuse_then_two_historical_links_detach_only_after_new_consent,
        contracts.test_cited_history_even_outside_current_binding_holds_before_cascade,
        contracts.test_private_orphan_is_not_an_unused_shared_source,
    ],
)
async def test_reviewed_delete(drill, workspace, vk_sources, contract):
    async with without_schedules(seal=True, sources=True):
        await contract(workspace, vk_sources)


async def test_usage_across_reversal(drill, workspace, vk_sources):
    own, foreign = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic reader"))
        await execution_plan_service.publish(task.id, task.version, _vk_collect(own))

        async def verify():
            async with async_session_maker() as db:
                keys = await current_source_reader_keys(db, tenant, [own, foreign])
                assert (await db.execute(select(keys))).all() == [(own, task.id)]
                source = await db.get(Source, own)
                from app.types import ActionType

                identity = await task_service.action_actor(db, ActionType.VIEW)
                hints = await _source_hints(db, [source], can_view_legacy=True, identity=identity, count_usage=True)
                assert set(hints.blockers) == {own}
                assert hints.usage == {own: 1}

        await verify()
        async with without_schedules(seal=True, sources=True):
            await verify()
        await verify()


@pytest.mark.parametrize(
    "table,seal", [("t12_drill.social_sources", "t101_no_owner"), ("t101_hold.agent_task_sources", "t101_no_links")]
)
async def test_jobs_alone_cannot_authorize_source_removal(drill, workspace, vk_sources, table, seal):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with without_schedules(seal=True, sources=True):
            async with async_session_maker() as db:
                await db.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT {seal}"))
                await db.execute(text(f"ALTER TABLE {table} ADD CONSTRAINT {seal} CHECK (true)"))
                with pytest.raises(SourceDeleteScopeError):
                    await current_source_reader_keys(db, tenant, list(vk_sources))
                with pytest.raises(SourceDeleteScopeError):
                    await delete_source(db, source_id=vk_sources[0], tenant_id=tenant)
                assert await db.get(Source, vk_sources[0]) is not None


async def test_pending_collection_holds_source(drill, workspace, vk_sources):
    from app.models.scheduling.job import Job
    from tests.jobs.test_p22_t12_system_schedules import NOW

    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with without_schedules(seal=True, sources=True):
            async with async_session_maker() as db:
                db.add(
                    Job(
                        tenant_id=tenant,
                        job_type="collect",
                        status="pending",
                        run_at=NOW,
                        payload={"task_plan": {"source_scope": "selected"}, "source_ids": [vk_sources[0]]},
                    )
                )
                await db.flush()
                result = await delete_source(db, source_id=vk_sources[0], tenant_id=tenant)
                assert result.hold == "source_in_job"


async def test_deferred_foreign_binding_cannot_create_a_reader(drill, workspace, vk_sources):
    from sqlalchemy import update

    from app.models.planner import TaskPlanBinding

    own, foreign = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Check both endpoints"))
        await execution_plan_service.publish(task.id, task.version, _vk_collect(own))
        async with async_session_maker() as db:
            # The composite source FK is deferred. Never commit the contradictory row.
            point = await db.begin_nested()
            changed = await db.execute(
                update(TaskPlanBinding)
                .filter_by(task_id=task.id, tenant_id=tenant, source_id=own)
                .values(source_id=foreign)
            )
            assert changed.rowcount == 1
            keys = await current_source_reader_keys(db, tenant, [own, foreign])
            assert (await db.execute(select(keys))).all() == []
            await point.rollback()
            assert (await db.execute(select(keys))).all() == [(own, task.id)]


async def test_analytics_links_across_reversal(drill, workspace, vk_sources):
    from types import SimpleNamespace as NS

    from app.core.access_catalog import workspace_grants
    from app.core.permissions import permission_scope
    from app.web.analytics import _analysis_readers, _analysis_retry_context

    own, foreign = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Canonical source", visibility="private"))
        await execution_plan_service.publish(task.id, task.version, _vk_collect(own))

        row = NS(id=1127, tenant_id=tenant, source_id=own, source=NS(tenant_id=tenant, is_active=True))
        request = NS(state=NS(web_perms=NS(can=lambda model, action: action == "view")), query_params={})
        display = {
            "coverage": {"incomplete": False},
            "analysis_summary": "complete",
            "content_window_start": "2026-09-10T12:30:00+00:00",
            "content_window_end": "2026-09-10T19:45:00+00:00",
        }

        async def verify():
            context = await _analysis_retry_context(request, row, display)
            assert not context["task_labels"]
            assert context["task_links"] == [
                {
                    "id": task.id,
                    "name": "Canonical source",
                    "linked": True,
                    "url": f"/tasks/{task.id}?return_to=%2Fanalytics%2F1127",
                }
            ]
            assert await _analysis_readers(tenant, foreign, source_is_active=True, can_open=True) == ([], {}, {})
            assert await _analysis_readers(tenant, own, source_is_active=True, can_open=False) == ([], {}, {})
            with permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")):
                assert await _analysis_readers(tenant, own, source_is_active=True, can_open=True) == ([], {}, {})

        await verify()
        async with without_schedules(seal=True, sources=True):
            await verify()
        await verify()


async def test_analytics_requires_readable_linked_alias(drill, workspace, vk_sources):
    from sqlalchemy import event

    from app.core.database import async_engine
    from app.models.planner.legacy import LegacyTaskId
    from app.models.scheduling.agent_task import agent_task_sources
    from app.services.planner.legacy_migration import AGENT_NAMESPACE
    from app.web.analytics import _analysis_readers
    from tests.shared.legacy_schedules import AgentTask

    own, _ = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            linked, second, default = [
                AgentTask(tenant_id=tenant, name=name, job_type="collect", cron_expr="@once", is_active=False)
                for name in ("Linked", "Second", "All active")
            ]
            db.add_all([linked, second, default])
            await db.flush()
            await db.execute(agent_task_sources.insert().values(agent_task_id=linked.id, source_id=own))
            await db.execute(agent_task_sources.insert().values(agent_task_id=second.id, source_id=own))
            other = await seed_legacy_mirror(db, second, owner_user_id=workspace.user.id)
            mirror = await seed_legacy_mirror(db, linked, owner_user_id=workspace.user.id)
            await seed_legacy_mirror(db, default, owner_user_id=workspace.user.id)

        async def lookup(active=True, can_open=True):
            tasks, mapping, plans = await _analysis_readers(tenant, own, source_is_active=active, can_open=can_open)
            assert not plans
            assert {t.id for t in tasks} == ({linked.id, second.id, default.id} if active else {linked.id, second.id})
            return mapping

        alias_reads = []

        def capture(_conn, _cursor, statement, *_args):
            if "legacy_task_ids" in statement:
                alias_reads.append(statement)

        expected = {linked.id: mirror.id, second.id: other.id}
        event.listen(async_engine.sync_engine, "before_cursor_execute", capture)
        try:
            assert await lookup() == expected
        finally:
            event.remove(async_engine.sync_engine, "before_cursor_execute", capture)
        assert len(alias_reads) == 1
        assert await lookup(active=False) == expected
        assert await lookup(can_open=False) == {}
        async with async_session_maker() as db, db.begin():
            alias = await db.scalar(
                select(LegacyTaskId).where(
                    LegacyTaskId.tenant_id == tenant,
                    LegacyTaskId.legacy_namespace == AGENT_NAMESPACE,
                    LegacyTaskId.legacy_id == linked.id,
                )
            )
            alias.details = {"deleted": True}
        assert await lookup() == {second.id: other.id}
