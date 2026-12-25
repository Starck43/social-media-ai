"""T105 dependency inventory on disposable PostgreSQL; no provider or cutover."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.models import CollectedItem, Platform, Source
from app.models.planner import Task, TaskPlanBinding, TaskPlanRevision, TaskRun, TaskTrigger
from app.services.collection.planner import query_source_spec
from app.services.collection.source_deletion import current_source_reader_keys, plan_source_counts
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.types import PlatformType, SourceType
from tests.shared.legacy_schedules import AgentTask

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

CRON = "0 9 * * *"
DUE = datetime(2031, 1, 1, 9, tzinfo=timezone.utc)
PHRASE = "synthetic saved search phrase"


async def _stage_inventory_fixture(tenant_id, task_id, actor_id):
    async with async_session_maker() as db, db.begin():
        platform_id = await db.scalar(select(Platform.id).where(Platform.platform_type == PlatformType.VK))
        alias = AgentTask(
            tenant_id=tenant_id, name="Synthetic task-owned query", cron_expr=CRON, job_type="collect", is_active=False
        )
        db.add(alias)
        await db.flush()
        lane = query_source_spec(task_id=alias.id, platform="vk", query=PHRASE)
        scope = {"tenant_id": tenant_id, "platform_id": platform_id, "owner_user_id": actor_id}
        saved = Source(
            **scope,
            source_type=SourceType.SEARCH,
            name=lane.name,
            external_id="saved-search",
            params=lane.params,
            is_active=True,
        )
        technical = Source(
            **scope,
            source_type=SourceType.SEARCH,
            name=lane.name,
            external_id=lane.external_id,
            params=lane.params,
            owner_task_id=alias.id,
            lane_private=True,
            is_active=True,
        )
        replacement = Source(
            **scope, source_type=SourceType.GROUP, name="Replacement wall", external_id="102", is_active=True
        )
        db.add_all((saved, technical, replacement))
        await db.flush()
        assert saved.id != technical.id
        assert saved.params["query"] == technical.params["query"] == PHRASE

        # Persist the shape as a fixture, not via publish(), which normally
        # realigns an existing schedule. The reader must respect an actual old pin.
        task_key = {"tenant_id": tenant_id, "task_id": task_id}
        db.add_all(
            TaskPlanRevision(
                **task_key, revision=rev, scheduled_principal_id=actor_id, definition_encrypted=f"inert-revision-{rev}"
            )
            for rev in (1, 2)
        )
        await db.flush()
        db.add_all(
            TaskPlanBinding(**task_key, revision=rev, name="vk", kind="social_source", source_id=source_id)
            for rev, source_id in ((1, saved.id), (2, replacement.id))
        )
        trigger = TaskTrigger(
            **task_key,
            revision=1,
            principal_id=actor_id,
            cron_expression=CRON,
            timezone_name="UTC",
            enabled=True,
            next_due_at=DUE,
        )
        # This settled manual run is not another live revision pin.
        db.add_all(
            (
                trigger,
                TaskRun(
                    **task_key,
                    revision=1,
                    manual_actor_id=actor_id,
                    request_key="saved-vk-inventory",
                    fingerprint="a" * 64,
                    status="done",
                    effective_at=DUE,
                    admitted_inputs_encrypted="inert-history-fixture",
                    result={"source_ids": [saved.id]},
                ),
                CollectedItem(tenant_id=tenant_id, source_id=saved.id, content_hash=uuid4().hex * 2),
                CollectedItem(tenant_id=tenant_id, source_id=technical.id, content_hash=uuid4().hex * 2),
            )
        )
        await db.flush()
        return saved.id, technical.id, replacement.id, alias.id, trigger.id


async def _snapshot(tenant_id):
    model_types = (Task, AgentTask, Source, TaskPlanRevision, TaskPlanBinding, TaskTrigger, TaskRun, CollectedItem)
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET TRANSACTION READ ONLY"))
        rows = {}
        for model in model_types:
            table = model.__table__
            result = await db.execute(
                select(table).where(table.c.tenant_id == tenant_id).order_by(*table.primary_key.columns)
            )
            rows[model] = result.all()
        return rows


async def _assert_inventory(tenant_id, source_ids, *, reader_pairs, plan_counts):
    before = await _snapshot(tenant_id)
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET TRANSACTION READ ONLY"))
        readers = await current_source_reader_keys(db, tenant_id, source_ids)
        actual = (await db.execute(select(readers.c.source_id, readers.c.reader_id))).all()
        assert sorted(actual) == sorted(reader_pairs)
        assert await plan_source_counts(db, tenant_id, source_ids) == plan_counts
    assert await _snapshot(tenant_id) == before
    return before


async def test_saved_search_pin_preserves_exact_source_and_reader_identity(workspace):
    tenant_id = workspace.tenants[0].id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic saved VK SEARCH"))
        saved_id, lane_id, replacement_id, alias_id, trigger_id = await _stage_inventory_fixture(
            tenant_id, task.id, workspace.user.id
        )
        source_ids = [saved_id, lane_id, replacement_id]
        before = await _assert_inventory(
            tenant_id,
            source_ids,
            reader_pairs=[(saved_id, task.id), (lane_id, -alias_id), (replacement_id, task.id)],
            plan_counts={saved_id: 1, replacement_id: 1},
        )

        # Move only the synthetic pin. Keep the trigger/cursor, old binding,
        # source and history; no scheduler, job, or provider is started.
        async with async_session_maker() as db, db.begin():
            trigger = await db.get(TaskTrigger, trigger_id)
            assert trigger is not None and trigger.revision == 1 and trigger.next_due_at == DUE
            trigger.revision = 2

        after = await _assert_inventory(
            tenant_id,
            source_ids,
            reader_pairs=[(lane_id, -alias_id), (replacement_id, task.id)],
            plan_counts={replacement_id: 1},
        )
        assert len(before[TaskTrigger]) == len(after[TaskTrigger]) == 1
        trigger_before = dict(before.pop(TaskTrigger)[0]._mapping)
        trigger_after = dict(after.pop(TaskTrigger)[0]._mapping)
        assert trigger_before.pop("revision") == 1
        assert trigger_after.pop("revision") == 2
        trigger_before.pop("updated_at")
        trigger_after.pop("updated_at")
        assert trigger_before == trigger_after
        assert before == after
