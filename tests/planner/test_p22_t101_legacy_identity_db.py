"""Historical URL resolution with real permissions and a reversible private contraction."""

import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.agent.toolset.work_tasks import work_task_resolve_legacy
from app.api.v2.tasks import resolve_legacy
from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.models.planner import LegacyTaskId, Task
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.web.task_surface import legacy_task_link
from tests.shared.maintenance_storage import committed_contraction

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _visible(namespace, key, target):
    response = await legacy_task_link(SimpleNamespace(query_params={"embedded": "1"}), namespace, key)
    assert response.status_code == 302
    assert response.headers["location"] == f"/web/tasks/{target.id}?embedded=1"
    api = await resolve_legacy(namespace, key)
    assert api["task"].id == target.id and api["task"].title == target.title
    tool = await work_task_resolve_legacy(namespace, key)
    assert tool == {"namespace": namespace, "legacy_id": key, "task": api["task"].model_dump(mode="json")}


async def _unavailable(namespace, key):
    assert await legacy_task_link(SimpleNamespace(), namespace, key) is None
    with pytest.raises(HTTPException) as exc:
        await resolve_legacy(namespace, key)
    assert exc.value.status_code == 404
    tool = await work_task_resolve_legacy(namespace, key)
    assert tool["code"] == "work_task_unavailable" and "task" not in tool


async def _alias(workspace, namespace, key, target, details=None):
    async with async_session_maker() as db, db.begin():
        row = LegacyTaskId(
            tenant_id=workspace.tenants[0].id,
            legacy_namespace=namespace,
            legacy_id=key,
            task_id=target.id,
            details=details,
        )
        db.add(row)
        await db.flush()
        return row.id


async def test_aliases_survive_committed_contraction_and_restore(workspace):
    if not os.environ.get("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires the named disposable clone for committed removal")
    with workspace.scope():
        raw = await task_service.create(CreateTask(title="Unrelated canonical card"))
        planner = await task_service.create(CreateTask(title="Planner card"))
        agent = await task_service.create(CreateTask(title="Transferred card"))
        await _unavailable("agent", raw.id)
        await _alias(workspace, "planner", raw.id, planner)
        await _alias(workspace, "agent", raw.id, agent, {"execution_owner": "task_trigger", "deleted": False})

        async def compare():
            await _visible("agent", raw.id, agent)
            await _visible("planner", raw.id, planner)
            with workspace.scope(1):
                await _unavailable("agent", raw.id)
            with permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")):
                await _unavailable("planner", raw.id)

        await compare()
        async with committed_contraction():
            await compare()
        await compare()


async def test_tombstones_unresolved_and_deleted_targets_never_fall_back_to_same_number(workspace):
    with workspace.scope():
        raw = await task_service.create(CreateTask(title="Still visible"))
        target = await task_service.create(CreateTask(title="Alias target"))
        pk = await _alias(workspace, "agent", raw.id, target)
        await _visible("agent", raw.id, target)
        for details in ({"deleted": True}, {"deleted": "false"}, {"deleted": None}, ["ambiguous"]):
            async with async_session_maker() as db, db.begin():
                (await db.get(LegacyTaskId, pk)).details = details
            await _unavailable("agent", raw.id)
        async with async_session_maker() as db, db.begin():
            row = await db.get(LegacyTaskId, pk)
            row.details = None
            row.resolution = "restricted"
            row.task_id = None
        await _unavailable("agent", raw.id)
        async with async_session_maker() as db, db.begin():
            row = await db.get(LegacyTaskId, pk)
            row.resolution = "mapped"
            row.task_id = target.id
            (await db.get(Task, target.id)).deleted_at = datetime.now(timezone.utc)
        await _unavailable("agent", raw.id)
        assert (await task_service.get(raw.id)).title == raw.title


async def test_out_of_range_alias_is_opaque_on_all_surfaces(workspace):
    with workspace.scope():
        await _unavailable("agent", 2**63)


@pytest.mark.parametrize("lock", [False, True])
async def test_resolution_rechecks_cached_owner_after_concurrent_edit(workspace, lock):
    from app.services.planner.legacy_identity import resolve_legacy_task

    with workspace.scope():
        target = await task_service.create(CreateTask(title="Original owner"))
        await _alias(workspace, "agent", 7, target)
        key = dict(tenant_id=workspace.tenants[0].id, namespace="agent", legacy_id=7)
        async with async_session_maker() as reader:
            cached = await resolve_legacy_task(reader, **key)
            assert cached.owner_user_id == workspace.user.id
            async with async_session_maker() as other, other.begin():
                current = await other.get(Task, target.id, with_for_update=True)
                current.owner_user_id = workspace.other_user.id
                current.version += 1
            resolved = await resolve_legacy_task(reader, **key, lock=lock)
            assert resolved is cached and resolved.owner_user_id == workspace.other_user.id
            assert resolved.version == current.version


async def test_locked_resolution_locks_only_the_selected_alias_until_rollback(workspace):
    from app.services.planner.legacy_migration import resolve_legacy_task

    with workspace.scope():
        target = await task_service.create(CreateTask(title="Locked alias target"))
        pk = await _alias(workspace, "agent", 7, target)
        stmt = select(LegacyTaskId.id).where(LegacyTaskId.id == pk).with_for_update(nowait=True)
        async with async_session_maker() as reader, async_session_maker() as other:
            key = dict(tenant_id=workspace.tenants[0].id, namespace="agent", legacy_id=7)
            assert (await resolve_legacy_task(reader, **key)).id == target.id
            async with other.begin():
                assert await other.scalar(stmt) == pk
            assert (await resolve_legacy_task(reader, **key, lock=True)).id == target.id
            async with other.begin():
                assert (
                    await other.scalar(select(Task.id).where(Task.id == target.id).with_for_update(nowait=True))
                    == target.id
                )
            with pytest.raises(DBAPIError) as busy:
                async with other.begin():
                    await other.scalar(stmt)
            assert busy.value.orig.sqlstate == "55P03"
            await reader.rollback()
            async with other.begin():
                assert await other.scalar(stmt) == pk
