"""T96.C5: storage witness vs live access on a disposable tombstone, not hard deletion."""

import json
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256

import pytest
from sqlalchemy import literal_column, or_, select, text

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import CollectedItem, Job, Source
from app.models.planner import Task, TaskPlanBinding, TaskPlanRevision, TaskRun, TaskTrigger
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.services.task_execution_plans import execution_plan_service as plans
from app.services.task_run_admission import task_run_service as runs
from app.services.task_run_triggers import task_trigger_service as triggers
from app.types import ActionType, SourceType
from scripts.rehearse_task_fence import _check_target
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
async def disposable():
    # Must run before the first workspace insert.
    if require_isolated_schema() != "t12_drill":
        pytest.skip("requires private T96 t12_drill")
    async with async_session_maker() as db:
        await _check_target(db)
        assert (await db.scalars(text("SELECT version_num FROM t12_drill.alembic_version"))).all() == ["0176"]


async def _publish(source_ids, *, producer):
    task = await task_service.create(CreateTask(title="Synthetic producer" if producer else "Shared reader"))
    bindings = [
        {"name": f"vk{i}", "capability": "vk.posts.read", "resource_id": sid, "vk_access": {"mode": "api"}}
        for i, sid in enumerate(source_ids)
    ]
    operation = "social.collect" if producer else "social.cached"
    plan = {
        "steps": [{"name": "read", "operation": operation, "bindings": [b["name"] for b in bindings]}],
        "bindings": bindings,
    }
    if producer:
        plan["trigger"] = {"type": "schedule", "cron": "* * * * *", "timezone": "UTC"}
    return await plans.publish(task.id, task.version, json.dumps(plan), require_runnable=True)


async def _manual(ref, key):
    return await runs.admit_manual(ref.task_id, expected_revision=ref.revision, request_key=key)


@pytest.fixture
async def pending(workspace, vk_sources):
    shared, _ = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            exclusive = Source(
                tenant_id=tenant,
                platform_id=(await db.get(Source, shared)).platform_id,
                name="Synthetic exclusive",
                external_id="102",
                source_type=SourceType.GROUP,
                params={},
                is_active=True,
            )
            db.add(exclusive)
            await db.flush()
            ids = (exclusive.id, shared)
        producer = await _publish(ids, producer=True)
        armed = await triggers.configure(
            producer.task_id, revision=producer.revision, expected_version=producer.task_version, enabled=True
        )
        assert armed.enabled and armed.next_due_at
        receipt = await _manual(producer, "producer")
        assert receipt.status == "pending" and receipt.job_id
        return ids, armed, receipt


async def _seed_completed(tenant, receipt, ids, *, shared_item=None):
    """No worker: model the terminal data of a real admission. Raw run_id denotes the Job."""
    async with async_session_maker() as db, db.begin():
        run = await db.get(TaskRun, receipt.run_id)
        job = await db.get(Job, receipt.job_id)
        assert run.tenant_id == job.tenant_id == tenant
        assert run.status == job.status == "pending"
        assert job.task_run_id == run.id and run.job_id == job.id
        assert (run.task_id, run.revision) == (receipt.task_id, receipt.revision)
        if shared_item is None:
            rows = []
            for sid in ids:
                body = f"synthetic item {sid}"
                rows.append(
                    CollectedItem(
                        tenant_id=tenant,
                        source_id=sid,
                        platform="vk",
                        external_id=f"post-{sid}",
                        content_hash=sha256(body.encode()).hexdigest(),
                        text=body,
                        run_id=job.id,
                    )
                )
            db.add_all(rows)
            await db.flush()
        else:
            rows = [await db.get(CollectedItem, shared_item)]
            assert rows[0].tenant_id == tenant and rows[0].run_id != job.id
        assert tuple(row.source_id for row in rows) == ids
        step = {"status": "done", "count": len(ids)}
        if shared_item is None:
            step["sources"] = [{"source_id": sid, "staged_items": 1} for sid in ids]
        refs = [{"kind": "collected", "id": row.id, "source_ids": [row.source_id]} for row in rows]
        run.result = {"coverage": "complete", "steps": {"read": step}, "artifacts": {"read": refs}}
        run.status = job.status = "done"
        job.finished_at = datetime.now(timezone.utc)
        return [{"kind": "collected", "id": row.id, "source_id": row.source_id} for row in rows]


async def _retire_fixture(armed, receipt):
    """Model only these fixture rows. Refuse anything except one finished producer and its skipped overlap."""
    async with async_session_maker() as db, db.begin():
        await _check_target(db)
        await db.execute(text("SET LOCAL lock_timeout = '2s'"))
        identity = await task_service.action_actor(db, ActionType.DELETE)
        task = await task_service._task(db, armed.task_id, identity, lock=True)
        task_service._editable(task, armed.task_version)
        assert task.owner_user_id == identity[1] and task.series_id == task.id
        assert task.parent_id is None and task.recurrence is None
        assert not await db.scalar(
            select(Task.id)
            .where(
                Task.tenant_id == identity[0],
                Task.id != task.id,
                or_(Task.parent_id == task.id, Task.series_id == task.id),
            )
            .limit(1)
        )
        # As for T05, fail on contention rather than waiting on a worker holding Job -> Run.
        query = select(TaskRun).filter_by(tenant_id=identity[0], task_id=task.id)
        jobs = select(Job).where(Job.tenant_id == identity[0], Job.task_run_id.in_(query.with_only_columns(TaskRun.id)))
        job = (await db.scalars(jobs.with_for_update(nowait=True))).one()
        history = (await db.scalars(query.order_by(TaskRun.id).with_for_update(nowait=True))).all()
        if job.status != "done" or any(row.status not in {"done", "skipped"} for row in history):
            raise PlannerConflict("unsettled_fixture")
        completed, skipped = history
        assert completed.id == receipt.run_id == job.task_run_id and completed.job_id == receipt.job_id == job.id
        assert completed.status == "done" and completed.result["artifacts"]["read"] and job.finished_at
        assert completed.revision == skipped.revision == armed.revision
        assert skipped.status == "skipped" and skipped.job_id is None
        assert (skipped.trigger_id, skipped.occurrence_at) == (armed.trigger_id, armed.next_due_at)
        trigger = await db.get(TaskTrigger, armed.trigger_id, with_for_update={"nowait": True})
        assert (trigger.tenant_id, trigger.task_id, trigger.revision) == (identity[0], task.id, armed.revision)
        assert trigger.enabled and trigger.next_due_at > armed.next_due_at
        next_due = trigger.next_due_at
        disabled = await triggers.configure(
            task.id, revision=armed.revision, expected_version=armed.task_version, enabled=False, session=db
        )
        assert disabled.trigger_id == trigger.id and not disabled.enabled and disabled.next_due_at is None
        task.deleted_at = datetime.now(timezone.utc)
        task.version += 1
        return next_due


async def _witness(tenant, *, include_controls=False, reader=None):
    """Same-cluster, short-lived tuple versions only. No result or encrypted payload exported."""
    models = [TaskPlanRevision, TaskPlanBinding, Source, TaskRun, Job, CollectedItem]
    if include_controls:
        models.extend([Task, TaskTrigger])
    snapshot = {}
    async with async_session_maker() as db:
        for model in models:
            keys = tuple(model.__table__.primary_key.columns)
            query = select(*keys, literal_column("xmin::text")).where(model.tenant_id == tenant).order_by(*keys)
            snapshot[model] = (await db.execute(query)).all()
        if reader is not None:
            snapshot[Task] = (
                await db.execute(
                    select(Task.id, literal_column("xmin::text")).filter_by(tenant_id=tenant, id=reader.task_id)
                )
            ).one()
    return snapshot


async def _schedule_replay(armed):
    async with async_session_maker() as db, db.begin():
        trigger = await db.get(TaskTrigger, armed.trigger_id)
        return await runs.admit_scheduled(trigger, occurrence_at=armed.next_due_at, now=armed.next_due_at, session=db)


async def test_unsettled_or_stale_retirement_does_not_change_storage(workspace, pending):
    _, armed, receipt = pending
    tenant = workspace.tenants[0].id
    with workspace.scope():
        before = await _witness(tenant, include_controls=True)
        with pytest.raises(PlannerConflict, match="^planner_not_editable$"):
            await _retire_fixture(replace(armed, task_version=armed.task_version + 1), receipt)
        with pytest.raises(PlannerConflict, match="^unsettled_fixture$"):
            await _retire_fixture(armed, receipt)
    with workspace.scope(1), pytest.raises(PlannerUnavailable, match="^planner_unavailable$"):
        await _retire_fixture(armed, receipt)
    with workspace.scope(grants=workspace_grants("owner") - {("plannertask", ActionType.DELETE)}):
        with pytest.raises(PermissionError, match="^task_action_denied$"):
            await _retire_fixture(armed, receipt)
    with workspace.scope():
        assert await _witness(tenant, include_controls=True) == before


async def test_retirement_keeps_attribution_not_access_or_replay(workspace, pending):
    ids, armed, receipt = pending
    tenant = workspace.tenants[0].id
    with tenant_scope(tenant):
        # A genuine scheduled skip with an existing replay key and a FK to this trigger.
        assert await triggers.tick(tenant, armed.next_due_at) == {"due": 1, "enqueued": 0, "failed": 0}
        replay = await _schedule_replay(armed)
        assert replay.replayed and replay.status == "skipped" and replay.job_id is None
    with workspace.scope():
        items = await _seed_completed(tenant, receipt, ids)
        reader = await _publish(ids[1:], producer=False)
        second = await _manual(reader, "reader")
        assert await _seed_completed(tenant, second, ids[1:], shared_item=items[1]["id"]) == items[1:]
        safe = await runs.get_receipt(receipt.run_id)
        assert safe.status == "done" and safe.result == {
            "coverage": "complete",
            "steps": {"read": {"status": "done", "count": 2}},
        }
        assert (await _manual(armed, "producer")).replayed
        visible = await runs.results(receipt.run_id)
        assert visible["items"] == items and [s["source_id"] for s in visible["sources"]] == list(ids)
        sibling = await runs.results(second.run_id)
        assert sibling["items"] == items[1:]
        sibling_receipt = await runs.get_receipt(second.run_id)
        assert sibling_receipt.status == "done"
        before = await _witness(tenant, reader=reader)
        assert [len(before[m]) for m in (TaskPlanRevision, TaskPlanBinding, TaskRun, Job, CollectedItem)] == [
            2,
            3,
            3,
            2,
            2,
        ]

    # Withdraw the current request's source VIEW only, not membership or provider consent.
    with workspace.scope(grants=workspace_grants("owner") - {("source", ActionType.VIEW)}):
        assert await runs.get_receipt(receipt.run_id) == safe
        assert await runs.results(receipt.run_id) == {"run_id": receipt.run_id, "items": [], "sources": []}
        with pytest.raises(ExecutionPlanError, match="^resource_unavailable$"):
            await _manual(armed, "revoked")

    with workspace.scope():
        assert await runs.results(receipt.run_id) == visible
        next_due = await _retire_fixture(armed, receipt)
        async with async_session_maker() as db:
            assert (await db.get(Task, armed.task_id)).deleted_at is not None
            trigger = await db.get(TaskTrigger, armed.trigger_id)
            assert not trigger.enabled and trigger.next_due_at is None
            links = await db.execute(
                select(TaskPlanBinding.task_id, TaskPlanBinding.revision, TaskPlanBinding.source_id).where(
                    TaskPlanBinding.tenant_id == tenant
                )
            )
            assert set(links) == {
                (armed.task_id, armed.revision, ids[0]),
                (armed.task_id, armed.revision, ids[1]),
                (reader.task_id, reader.revision, ids[1]),
            }
            raw = (await db.scalars(select(CollectedItem).filter_by(tenant_id=tenant))).all()
            assert {(r.id, r.source_id, r.run_id, r.text) for r in raw} == {
                (item["id"], item["source_id"], receipt.job_id, f"synthetic item {item['source_id']}") for item in items
            }
        for operation in (
            lambda: task_service.get(armed.task_id),
            lambda: plans.load_for_admission(armed.task_id, armed.revision),
            lambda: runs.get_receipt(receipt.run_id),
            lambda: runs.results(receipt.run_id),
            lambda: _manual(armed, "producer"),
            lambda: _manual(armed, "fresh"),
        ):
            with pytest.raises(PlannerUnavailable, match="^planner_unavailable$"):
                await operation()
        assert await runs.get_receipt(second.run_id) == sibling_receipt
        assert await runs.results(second.run_id) == sibling
        assert (await _manual(reader, "reader")).replayed
        resolved = await plans.load_for_admission(reader.task_id, reader.revision)
        assert [r.selection.resource_id for r in resolved.resources] == [ids[1]]

    with tenant_scope(tenant):
        with pytest.raises(PlannerUnavailable, match="^planner_unavailable$"):
            await _schedule_replay(armed)
        assert await triggers.tick(tenant, next_due) == {"due": 0, "enqueued": 0, "failed": 0}
        assert await _witness(tenant, reader=reader) == before
