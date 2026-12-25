"""P22-T96: simulated lanes only. No provider or scheduler process."""

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from app.core.database import async_session_maker
from app.jobs.handlers import _resolve_sources
from app.models import Source
from app.models.collection.collection_seen import CollectionSeen
from app.services.collection.source_deletion import SourceDeleteBlocked, delete_source, plan_source_ids
from app.services.commands.task_deletion import task_deletion_service
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.types import SourceType
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
from tests.shared.legacy_schedules import AgentTask

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _delete_card(card):
    preview = await task_deletion_service.preview(card.id, scope="occurrence")
    await task_deletion_service.confirm(card.id, scope="occurrence", confirmation=preview.confirmation)


async def _lane(db, workspace, shared, *, external_id="lane", **owner):
    source = Source(
        tenant_id=workspace.tenants[0].id,
        platform_id=(await db.get(Source, shared)).platform_id,
        name="Synthetic lane",
        source_type=SourceType.SEARCH,
        external_id=external_id,
        params={},
        owner_user_id=workspace.user.id,
        is_active=True,
        **owner,
    )
    db.add(source)
    await db.flush()
    db.add(CollectionSeen(tenant_id=source.tenant_id, source_id=source.id, external_id="post", content_hash="a" * 64))
    return source.id


async def _check_quarantine(workspace, lane, shared):
    tenant = workspace.tenants[0].id
    async with async_session_maker() as db, db.begin():
        retained = await db.get(Source, lane)
        assert retained.owner_task_id is None and retained.owner_card_id is None
        assert retained.owner_user_id == workspace.user.id
        assert retained.lane_private and not retained.is_active
        assert await db.scalar(select(CollectionSeen.id).filter_by(tenant_id=tenant, source_id=lane))
        # Even a stale writer trying to erase privacy must not reactivate this lane.
        await db.execute(update(Source).filter_by(id=lane, tenant_id=tenant).values(is_active=True, lane_private=False))
    async with async_session_maker() as db:
        retained = await db.get(Source, lane)
        assert retained.lane_private and not retained.is_active
        assert list(await db.scalars(select(Source.id).where(Source.available_for_task_binding(tenant)))) == [shared]
    assert [s.id for s in await _resolve_sources(None)] == [shared]
    assert not await _resolve_sources(None, {"source_ids": [lane]})
    assert not await _resolve_sources(None, {"source_ids": [lane, shared]})


async def test_removing_owner_keeps_private_history_and_shared_revision(workspace, vk_sources):
    shared, foreign = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        owner = await task_service.create(CreateTask(title="First reader"))
        other = await task_service.create(CreateTask(title="Second reader"))
        await execution_plan_service.publish(owner.id, owner.version, _vk_collect(shared))
        ref = await execution_plan_service.publish(other.id, other.version, _vk_collect(shared))
        async with async_session_maker() as db, db.begin():
            lane = await _lane(db, workspace, shared, owner_card_id=owner.id)
        async with async_session_maker() as db, db.begin():
            assert await plan_source_ids(db, tenant, [shared, foreign, lane]) == {shared, lane}
            refused = await delete_source(db, tenant_id=tenant, source_id=lane)
            assert isinstance(refused, SourceDeleteBlocked) and refused.in_task_plan
            assert not refused.blocking_tasks
        await _delete_card(owner)
        await _check_quarantine(workspace, lane, shared)
        admitted = await execution_plan_service.load_for_admission(other.id, ref.revision)
        assert [r.selection.resource_id for r in admitted.resources] == [shared]
        async with async_session_maker() as db, db.begin():
            with pytest.raises(IntegrityError, match="cannot be reassigned"):
                async with db.begin_nested():
                    await db.execute(update(Source).filter_by(id=lane, tenant_id=tenant).values(owner_card_id=other.id))


async def test_card_id_from_other_workspace_is_not_an_owner(workspace, vk_sources):
    with workspace.scope(1):
        foreign = await task_service.create(CreateTask(title="Foreign owner"))
    with workspace.scope(), pytest.raises(IntegrityError, match="fk_source_owner_card"):
        async with async_session_maker() as db, db.begin():
            await _lane(db, workspace, vk_sources[0], owner_card_id=foreign.id)


@pytest.mark.parametrize("release_first", [True, False])
async def test_detaching_or_deleting_a_schedule_never_cascades_into_lane_history(workspace, vk_sources, release_first):
    shared, _ = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            schedule = AgentTask(
                tenant_id=tenant, name="Synthetic", cron_expr="0 9 * * *", job_type="collect", is_active=False
            )
            db.add(schedule)
            await db.flush()
            lane = await _lane(db, workspace, shared, owner_task_id=schedule.id)
            if release_first:
                await db.execute(
                    update(Source).filter_by(id=lane, tenant_id=tenant).values(owner_task_id=None, is_active=False)
                )
            await db.execute(delete(AgentTask).filter_by(tenant_id=tenant, id=schedule.id))
        await _check_quarantine(workspace, lane, shared)
