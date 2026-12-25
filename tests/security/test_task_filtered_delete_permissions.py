"""Schedule write boundaries against real scoped rows and pending jobs."""

from datetime import datetime, timezone

import pytest

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import PermissionDeniedError
from app.core.tenant_context import TenantContextError, tenant_scope
from app.models import Job
from app.models.managers.base_manager import BaseManager
from scripts.migrations.schedule_commands import ScheduleCommands
from tests.shared.legacy_enqueue import create_legacy_job
from tests.shared.legacy_schedules import AgentTask, schedule_rows
from tests.shared.legacy_task_creation import create_legacy_schedule, seed_legacy_mirror
from tests.shared.legacy_task_deletion import delete_legacy_schedules

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = pytest.mark.tenancy


async def _schedule(workspace, name="private-task", index=0):
    with workspace.scope(index):
        task = await create_legacy_schedule(name=name, job_type="digest", cron_expr="@once")
        job = await create_legacy_job(agent_task_id=task.id, job_type="digest", run_at=datetime.now(timezone.utc))
    return task, job


async def _check_pair(workspace, pair, *, present, index=0):
    task, job = pair
    with workspace.scope(index):
        assert await schedule_rows.filter(id=task.id).exists() is present
        assert await Job.objects.filter(id=job.id).exists() is present


@pytest.mark.parametrize("filters", [{"name": "private-task"}, {"id": 91}, {}], ids=["name", "id", "all"])
async def test_filtered_delete_refuses_actor_without_delete_before_storage(workspace, filters):
    # Any attempted query against this sentinel fails the test.
    with workspace.scope(grants=workspace_grants("viewer")):
        with pytest.raises(PermissionDeniedError, match="agenttask.delete"):
            await ScheduleCommands().reject_bulk_delete(session=object(), **filters)


async def test_batch_refusal_does_not_replace_the_update_permission_check(workspace):
    with workspace.scope(grants=workspace_grants("viewer")):
        with pytest.raises(PermissionDeniedError, match="agenttask.update"):
            await ScheduleCommands().reject_bulk_update(is_active=True)


@pytest.mark.parametrize("field", ["name", "id", "all"])
async def test_filtered_delete_preserves_allowed_filters_and_count(workspace, field):
    target = await _schedule(workspace)
    neighbor = await _schedule(workspace, "neighbor")
    foreign = await _schedule(workspace, index=1)
    filters = {} if field == "all" else {field: getattr(target[0], field)}
    with workspace.scope():
        assert await delete_legacy_schedules(**filters) == (2 if field == "all" else 1)
    await _check_pair(workspace, target, present=False)
    await _check_pair(workspace, neighbor, present=field != "all")
    await _check_pair(workspace, foreign, present=True, index=1)


async def test_filtered_delete_deletes_nothing_when_no_row_matches(workspace):
    target = await _schedule(workspace)
    with workspace.scope():
        assert await delete_legacy_schedules(name="missing") == 0
    await _check_pair(workspace, target, present=True)


async def test_filtered_delete_keeps_explicit_operator_bypass(workspace):
    target = await _schedule(workspace)
    with tenant_scope(bypass=True):
        assert await delete_legacy_schedules(id=target[0].id) == 1
    await _check_pair(workspace, target, present=False)


async def test_filtered_delete_rechecks_right_before_each_attempt(workspace):
    first = await _schedule(workspace)
    second = await _schedule(workspace, "second")
    async with async_session_maker() as session, session.begin():
        with workspace.scope():
            assert await delete_legacy_schedules(session=session, id=first[0].id) == 1
        with workspace.scope(grants=workspace_grants("viewer")):
            with pytest.raises(PermissionDeniedError, match="agenttask.delete"):
                await delete_legacy_schedules(session=session, id=second[0].id)
    await _check_pair(workspace, first, present=False)
    await _check_pair(workspace, second, present=True)


@pytest.mark.parametrize("route", ["queryset", "base"])
@pytest.mark.parametrize("role", ["owner", "viewer"])
async def test_direct_delete_cannot_detach_a_pending_job(workspace, route, role):
    task, job = await _schedule(workspace)
    with workspace.scope(grants=workspace_grants(role)):
        with pytest.raises(PermissionError, match="AgentTask"):
            if route == "queryset":
                await schedule_rows.filter(id=task.id).exclude(name="other").delete()
            else:
                await BaseManager(AgentTask).delete(id=task.id)
        assert (await Job.objects.get(id=job.id)).agent_task_id == task.id
    await _check_pair(workspace, (task, job), present=True)


@pytest.mark.parametrize("operation", ["create", "update_by_id", "delete_by_id"])
@pytest.mark.parametrize("role", ["owner", "viewer"])
async def test_generic_single_write_preserves_schedule_and_pending_job(workspace, operation, role):
    task, job = await _schedule(workspace)
    manager = BaseManager(AgentTask)
    with workspace.scope(grants=workspace_grants(role)):
        with pytest.raises(PermissionError, match="AgentTask"):
            if operation == "create":
                await manager.create(name="other", job_type="digest", cron_expr="@once")
            elif operation == "update_by_id":
                await manager.update_by_id(task.id, cron_expr="0 7 * * *")
            else:
                await manager.delete_by_id(task.id)
    with workspace.scope():
        assert not await schedule_rows.filter(name="other").exists()
        assert (await schedule_rows.get(id=task.id)).cron_expr == "@once"
        assert (await Job.objects.get(id=job.id)).agent_task_id == task.id


async def test_operator_cleanup_by_tenant_removes_only_its_queued_jobs(workspace):
    target = await _schedule(workspace)
    foreign = await _schedule(workspace, index=1)
    with tenant_scope(bypass=True):
        assert await delete_legacy_schedules(tenant_id=target[0].tenant_id) == 1
    await _check_pair(workspace, target, present=False)
    await _check_pair(workspace, foreign, present=True, index=1)


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"is_active": True}, id="rearm"),
        pytest.param({"is_active": False, "payload": {"period": "week"}}, id="mixed-stop"),
        pytest.param({"is_active": 0}, id="zero"),
        pytest.param({"cron_expr": "0 7 * * *"}, id="plan"),
        pytest.param({"last_status": "done"}, id="outcome"),
        pytest.param({}, id="empty"),
    ],
)
async def test_retired_single_edit_keeps_schedule_and_queue(workspace, changes):
    from app.tasks.schedule_storage import ScheduleRetired

    task, job = await _schedule(workspace)
    if changes.get("is_active") is True:
        with workspace.scope():
            assert not (await ScheduleCommands().stop(task.id, is_active=False)).is_active
    with workspace.scope(), pytest.raises(ScheduleRetired, match="retired_schedule_update"):
        await ScheduleCommands().stop(task.id, **changes)
    # A platform grant cannot choose an owning workspace for a single-row change.
    with tenant_scope(bypass=True), pytest.raises(TenantContextError, match="require the owning workspace"):
        await ScheduleCommands().stop(task.id, **changes)
    with workspace.scope():
        stored = await schedule_rows.get(id=task.id)
        assert stored.is_active is (changes.get("is_active") is not True)
        assert (stored.payload, stored.cron_expr, stored.last_status) == (
            task.payload,
            task.cron_expr,
            task.last_status,
        )
        assert await Job.objects.filter(id=job.id).exists() is (changes.get("is_active") is not True)


async def test_stop_preserves_actor_scope_and_caller_rollback(workspace):
    task, job = await _schedule(workspace)
    with workspace.scope(grants=workspace_grants("viewer")):
        with pytest.raises(PermissionDeniedError, match="agenttask.update"):
            await ScheduleCommands().stop(task.id, session=object(), is_active=False)
    with workspace.scope(1):
        assert await ScheduleCommands().stop(task.id, is_active=False) is None
    with workspace.scope():
        async with async_session_maker() as db:
            stopped = await ScheduleCommands().stop(task.id, session=db, is_active=False)
            assert stopped.is_active is False
            assert await db.get(Job, job.id) is None
            await db.rollback()
        assert (await schedule_rows.get(id=task.id)).is_active
        assert (await Job.objects.get(id=job.id)).agent_task_id == task.id


async def test_operator_can_stop_an_obsolete_plan_without_revalidating_it(workspace):
    from sqlalchemy import select

    from app.models.planner import LegacyTaskId

    task, pending = await _schedule(workspace)
    obsolete = {"task_plan": {"version": 999}}
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            row = await db.get(AgentTask, task.id)
            row.payload = obsolete
            await db.flush()
            mirror = await seed_legacy_mirror(db, row, owner_user_id=workspace.user.id)
        stopped = await ScheduleCommands().stop(task.id, is_active=False)
        assert not stopped.is_active and stopped.payload == obsolete
        assert not await Job.objects.filter(id=pending.id).exists()
        async with async_session_maker() as db:
            mapping = await db.scalar(
                select(LegacyTaskId).filter_by(tenant_id=task.tenant_id, legacy_namespace="agent", legacy_id=task.id)
            )
            assert mapping.task_id == mirror.id and mapping.details["is_active"] is False


async def test_historical_edits_preserve_update_grants_and_transaction(workspace):
    from tests.shared.legacy_task_edits import update_legacy_schedule

    task, job = await _schedule(workspace)
    with workspace.scope(grants=workspace_grants("viewer")):
        with pytest.raises(PermissionDeniedError, match="agenttask.update"):
            await update_legacy_schedule(task.id, session=object(), is_active=True)
    with workspace.scope(1):
        assert await update_legacy_schedule(task.id, name="foreign") is None
    with workspace.scope():
        async with async_session_maker() as db:
            edited = await update_legacy_schedule(task.id, session=db, cron_expr="0 7 * * *")
            assert edited.cron_expr == "0 7 * * *"
            assert await db.get(Job, job.id) is None
            await db.rollback()
        stored = await schedule_rows.get(id=task.id)
        assert (stored.name, stored.cron_expr) == (task.name, task.cron_expr)
        assert (await Job.objects.get(id=job.id)).agent_task_id == task.id


@pytest.mark.parametrize("route", ["id", "name", "all", "operator"])
async def test_retired_delete_preserves_schedule_alias_lane_and_queue(workspace, vk_sources, route):
    from app.models import Source
    from app.models.planner import Task
    from app.tasks.schedule_storage import ScheduleRetired
    from app.types import SourceType

    task, job = await _schedule(workspace)
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            current = await schedule_rows.get(id=task.id, session=db)
            assert current is not None and current.tenant_id == task.tenant_id
            mirror = await seed_legacy_mirror(db, current, owner_user_id=workspace.user.id)
            shared = await db.get(Source, vk_sources[0])
            lane = Source(
                tenant_id=task.tenant_id,
                platform_id=shared.platform_id,
                name="Owned lane",
                external_id="dc-owned",
                source_type=SourceType.SEARCH,
                owner_task_id=task.id,
                owner_user_id=workspace.user.id,
                is_active=True,
            )
            db.add(lane)
            await db.flush()
            mirror_id, lane_id = mirror.id, lane.id

    scope = tenant_scope(bypass=True) if route == "operator" else workspace.scope()
    with scope:
        async with async_session_maker() as db, db.begin():
            with pytest.raises(ScheduleRetired, match="retired_schedule_delete"):
                if route == "id":
                    await ScheduleCommands().reject_delete(task.id, session=db)
                elif route == "operator":
                    await ScheduleCommands().reject_bulk_delete(tenant_id=task.tenant_id, session=db)
                else:
                    filters = {"name": task.name} if route == "name" else {}
                    await ScheduleCommands().reject_bulk_delete(session=db, **filters)
            assert not db.deleted and not db.dirty
            assert (await db.get(Job, job.id)).agent_task_id == task.id
    with workspace.scope():
        async with async_session_maker() as db:
            assert (await db.get(Task, mirror_id)).deleted_at is None
            kept = await db.get(Source, lane_id)
            assert kept.is_active and kept.owner_task_id == task.id
            assert kept.owner_user_id == workspace.user.id
        await _check_pair(workspace, (task, job), present=True)


@pytest.mark.parametrize("filtered", [False, True])
async def test_historical_delete_keeps_caller_rollback_and_grants(workspace, filtered):
    from sqlalchemy import select

    from app.models.planner import LegacyTaskId, Task
    from app.services.planner.legacy_migration import project_legacy_task
    from tests.shared.legacy_task_deletion import delete_legacy_schedule

    task, job = await _schedule(workspace)
    with workspace.scope(grants=workspace_grants("viewer")):
        with pytest.raises(PermissionDeniedError, match="agenttask.delete"):
            if filtered:
                await delete_legacy_schedules(session=object(), id=task.id)
            else:
                await delete_legacy_schedule(task.id, session=object())
    with workspace.scope(1):
        if filtered:
            assert await delete_legacy_schedules(id=task.id) == 0
        else:
            assert not await delete_legacy_schedule(task.id)
            assert not await ScheduleCommands().reject_delete(task.id)
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            current = await schedule_rows.get(id=task.id, session=db)
            assert current is not None and current.tenant_id == task.tenant_id
            mirror = await seed_legacy_mirror(db, current, owner_user_id=workspace.user.id)
        lookup = select(LegacyTaskId).filter_by(tenant_id=task.tenant_id, legacy_namespace="agent", legacy_id=task.id)
        async with async_session_maker() as db:
            if filtered:
                assert await delete_legacy_schedules(id=task.id, session=db) == 1
            else:
                assert await delete_legacy_schedule(task.id, session=db)
            assert await db.get(AgentTask, task.id) is None
            assert await db.get(Job, job.id) is None
            alias = (await db.scalars(lookup)).one()
            assert alias.task_id == mirror.id and alias.resolution == "mapped"
            assert alias.resolution_reason == "legacy_deleted" and alias.details["deleted"] is True
            assert (await db.get(Task, mirror.id)).deleted_at is not None
            await db.rollback()
        await _check_pair(workspace, (task, job), present=True)
        assert (await project_legacy_task(task.tenant_id, "agent", task.id)).id == mirror.id
