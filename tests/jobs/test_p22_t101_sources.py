"""Exercise the same reviewed deletion contracts with the legacy stores parked."""

import pytest
from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.models import Source
from app.services.collection.source_deletion import SourceDeleteScopeError, current_source_reader_keys, delete_source
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.web.sources import _delete_blockers
from tests.collection import test_p22_t96_source_delete_db as contracts
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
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
            usage = {}
            assert set(await _delete_blockers([source], {}, usage=usage)) == {own}
            assert usage == {own: 1}

        await verify()
        async with without_schedules(seal=True, sources=True):
            await verify()
        await verify()


@pytest.mark.parametrize(
    "table,seal", [("t12_drill.sources", "t101_no_owner"), ("t101_hold.agent_task_sources", "t101_no_links")]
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
