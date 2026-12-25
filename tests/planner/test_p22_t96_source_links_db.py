"""One/two-source overlap under the existing socket-only t12_drill guard."""

import json
from datetime import datetime, timezone
from hashlib import sha256
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _claimed_outcome, execute_job
from app.models import CollectedItem, Job, Source
from app.models.managers.job_manager import JobManager
from app.models.planner import LegacyTaskId, TaskPlanBinding, TaskPlanRevision, TaskRun, TaskTrigger
from app.services.billing.payer import configure_current_personal_account, consent_current_user_as_task_payer
from app.services.collection.source_deletion import SourceDeleteBlocked, delete_source
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.monitoring.collector import ContentCollector
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.legacy_migration import LegacyMappingConflict, _agent_fingerprint, project_legacy_task
from app.services.task_creation import prepare_task_plan_create
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_run_triggers import task_trigger_service
from app.services.task_run_worker import handle_task_run
from app.tasks.cron import next_run_at
from app.types import SourceType
from scripts.migrations.schedule_transfer import _agent_source_ids
from scripts.rehearse_collect_handoff import reverse, review, switch
from tests.planner import test_p22_t85_collect_handoff_db as handoff
from tests.shared.legacy_schedules import AgentTask, schedule_rows
from tests.shared.legacy_task_creation import create_task_with_sources

drill = handoff.drill
pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _pair(workspace, y):
    tenant = workspace.tenants[0].id
    async with async_session_maker() as db, db.begin():
        source = Source(
            tenant_id=tenant,
            platform_id=(await db.get(Source, y)).platform_id,
            name="Second local wall",
            external_id="102",
            source_type=SourceType.GROUP,
            params={},
            is_active=True,
        )
        db.add(source)
        await db.flush()
        x = source.id
    # Deliberately reverse the join's ID order. Neither ID is the foreign fixture.
    zone = "Europe/Kirov"
    cron = f"0 {(datetime.now(ZoneInfo(zone)).hour + 2) % 24} * * *"
    plan = prepare_task_plan_create(
        {},
        {
            "source_scope": "selected",
            "source_ids": [x, y],
            "vk_access": {"mode": "api"},
            "trigger": {"type": "schedule", "cron": cron, "timezone": zone},
        },
        job_type="collect",
    )
    schedule = await create_task_with_sources(
        task_values=dict(
            name="Paired collection",
            job_type="collect",
            cron_expr=cron,
            payload=plan.payload,
            is_active=True,
            next_run_at=next_run_at(cron, zone, after=datetime.now(timezone.utc)),
        ),
        source_ids=[x, y],
        tenant_id=tenant,
    )
    await configure_current_personal_account("5")
    await consent_current_user_as_task_payer(schedule.id)
    projection = await project_legacy_task(tenant, "agent", schedule.id)
    return (
        x,
        schedule.id,
        dict(
            expected_task_id=projection.id,
            expected_version=projection.version,
            expected_fingerprint=_agent_fingerprint(await schedule_rows.get(id=schedule.id)),
        ),
    )


async def _unpublished(schedule_id, expected):
    async with async_session_maker() as db:
        row = await db.get(AgentTask, schedule_id)
        assert row.is_active and _agent_fingerprint(row) == expected["expected_fingerprint"]
        for model in (TaskPlanRevision, TaskPlanBinding, TaskTrigger):
            assert not await db.scalar(select(model).filter_by(task_id=expected["expected_task_id"]))


async def _admitted(armed, selected):
    admitted = await execution_plan_service.load_for_admission(armed.task_id, armed.revision)
    assert [r.selection.resource_id for r in admitted.resources] == selected
    assert [b.resource_id for b in admitted.plan.bindings] == selected
    assert all(r.selection.vk_access.mode == "api" for r in admitted.resources)
    async with async_session_maker() as db:
        bindings = (
            await db.scalars(
                select(TaskPlanBinding)
                .filter_by(task_id=armed.task_id, revision=armed.revision)
                .order_by(TaskPlanBinding.name)
            )
        ).all()
        assert [(b.name, b.kind, b.source_id, b.connection_id) for b in bindings] == [
            (binding.name, "social_source", binding.resource_id, None) for binding in admitted.plan.bindings
        ]


async def test_two_cards_share_one_source_without_widening_or_transferring_ownership(drill, workspace, vk_sources):
    y, foreign = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        x, a, first = await _pair(workspace, y)
        b, second = await handoff._prepare(workspace, y)
        assert await review(a, **first) == {"status": "eligible", "binding_count": 2}
        assert await review(b, **second) == {"status": "eligible", "binding_count": 1}
        await _unpublished(a, first)
        await _unpublished(b, second)
        left = await switch(a, **first)
        right = await switch(b, **second)
        await _admitted(left, [x, y])
        await _admitted(right, [y])
        async with async_session_maker() as db, db.begin():
            only_pair = await delete_source(db, tenant_id=tenant, source_id=x)
            assert isinstance(only_pair, SourceDeleteBlocked) and only_pair.in_task_plan
            overlap = await delete_source(db, tenant_id=tenant, source_id=y)
            assert isinstance(overlap, SourceDeleteBlocked) and [r.task_id for r in overlap.last_source_tasks] == [b]
        assert await reverse(a, expected_task_id=left.task_id) == left.next_due_at
        await _admitted(right, [y])
        assert await reverse(b, expected_task_id=right.task_id) == right.next_due_at
        async with async_session_maker() as db:
            for schedule_id, ids in ((a, [x, y]), (b, [y])):
                row = await db.get(AgentTask, schedule_id)
                assert row.is_active and await _agent_source_ids(db, row) == sorted(ids)
            for source_id in (x, y):
                source = await db.get(Source, source_id)
                assert source.is_active and not source.lane_private
                assert source.owner_task_id is None and source.owner_card_id is None
    with workspace.scope(1):
        async with async_session_maker() as db:
            untouched = await db.get(Source, foreign)
            assert untouched.is_active and not untouched.lane_private


async def test_foreign_or_unresolved_identity_never_publishes(drill, workspace, vk_sources):
    with workspace.scope():
        _, schedule, expected = await _pair(workspace, vk_sources[0])
    with workspace.scope(1):
        assert (await review(schedule, **expected))["status"] == "hold"
        with pytest.raises(LegacyMappingConflict, match="standalone_required"):
            await switch(schedule, **expected)
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            alias = await db.scalar(
                select(LegacyTaskId).filter_by(
                    tenant_id=workspace.tenants[0].id, legacy_namespace="agent", legacy_id=schedule
                )
            )
            alias.resolution, alias.task_id = "unresolved", None
        assert await review(schedule, **expected) == {"status": "hold", "reason": "standalone_required"}
        with pytest.raises(LegacyMappingConflict, match="standalone_required"):
            await switch(schedule, **expected)
        await _unpublished(schedule, expected)


@pytest.mark.parametrize("private", [False, True])
async def test_changed_source_holds_the_entire_pair_after_eligible_review(drill, workspace, vk_sources, private):
    with workspace.scope():
        x, schedule, expected = await _pair(workspace, vk_sources[0])
        assert (await review(schedule, **expected))["status"] == "eligible"
        async with async_session_maker() as db, db.begin():
            source = await db.get(Source, x)
            if private:
                source.owner_task_id = schedule
            else:
                source.is_active = False
        assert (await review(schedule, **expected))["status"] == "hold"
        if private:
            with pytest.raises(LegacyMappingConflict, match="owned_source"):
                await switch(schedule, **expected)
        else:
            with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
                await switch(schedule, **expected)
        await _unpublished(schedule, expected)


@pytest.mark.parametrize("limited", [False, True])
async def test_reverse_pair_only_after_one_settled_receipt(drill, workspace, vk_sources, monkeypatch, limited):
    y = vk_sources[0]
    tenant = workspace.tenants[0].id
    collect = AsyncMock(
        side_effect=[
            {"staged": 0, "content_hashes": []},
            {"staged": 0, "content_hashes": [], "public_coverage_limited": limited},
        ]
    )
    monkeypatch.setattr(ContentCollector, "collect_from_source", collect)
    with workspace.scope():
        x, schedule, expected = await _pair(workspace, y)
        armed = await switch(schedule, **expected)
    with tenant_scope(tenant):
        assert (await task_trigger_service.tick(tenant, armed.next_due_at))["enqueued"] == 1
    async with async_session_maker() as db:
        run = (await db.scalars(select(TaskRun).filter_by(tenant_id=tenant))).one()
        job = (await db.scalars(select(Job).filter_by(tenant_id=tenant))).one()
        assert run.job_id == job.id and job.task_run_id == run.id and job.agent_task_id is None
    with workspace.scope(), pytest.raises(LegacyMappingConflict, match="unsettled_occurrence"):
        await reverse(schedule, expected_task_id=armed.task_id)
    claimed = await JobManager.claim_job(job.id, now=armed.next_due_at)
    assert claimed is not None
    worker_receipt = await execute_job(claimed, handle_task_run)
    assert _claimed_outcome(worker_receipt)["status"] == "done"
    assert sorted(call.args[0].id for call in collect.await_args_list) == sorted([x, y])
    with workspace.scope():
        if limited:
            receipt = await task_run_service.get_receipt(run.id)
            assert receipt.status == "done" and receipt.result["coverage"] == "partial"
            with pytest.raises(LegacyMappingConflict, match="unsettled_occurrence"):
                await reverse(schedule, expected_task_id=armed.task_id, worker_receipt=worker_receipt)
            assert not (await schedule_rows.get(id=schedule)).is_active
            return
        cursor = await reverse(schedule, expected_task_id=armed.task_id, worker_receipt=worker_receipt)
        row = await schedule_rows.get(id=schedule)
        assert row.is_active and row.next_run_at == cursor > armed.next_due_at
        assert (await task_run_service.get_receipt(run.id)).status == "done"
        with pytest.raises(ExecutionPlanError, match="plan_revision_unavailable"):
            await execution_plan_service.load_for_admission(armed.task_id, armed.revision)
        async with async_session_maker() as db:
            assert await _agent_source_ids(db, row) == sorted([x, y])
            trigger = await db.scalar(select(TaskTrigger).filter_by(task_id=armed.task_id))
            assert trigger is not None and not trigger.enabled


@pytest.mark.parametrize("history", ["intact", "pruned", "busy", "other_source"])
async def test_reverse_checks_persisted_items_including_deduplicated_rows(
    drill, workspace, vk_sources, monkeypatch, history
):
    """No provider calls. Use the actual worker's nonempty read_posts receipt."""
    tenant, y = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        x, schedule, expected = await _pair(workspace, y)
        armed = await switch(schedule, **expected)
        # A separate canonical reader depends on Y; never arm a second poller.
        reader = await task_service.create(CreateTask(title="Synthetic shared reader"))
        saved = await execution_plan_service.publish(
            reader.id,
            reader.version,
            json.dumps(
                {
                    "steps": [{"name": "read", "operation": "social.cached", "bindings": ["shared"]}],
                    "bindings": [
                        {
                            "name": "shared",
                            "resource_id": y,
                            "capability": "vk.posts.read",
                            "vk_access": {"mode": "api"},
                        }
                    ],
                }
            ),
            require_runnable=True,
        )
        await _admitted(saved, [y])

    async def stage(sid, producer):
        digest = sha256(f"synthetic-{sid}".encode()).hexdigest()
        async with async_session_maker() as db, db.begin():
            item = CollectedItem(
                tenant_id=tenant,
                source_id=sid,
                platform="vk",
                external_id=f"synthetic-{sid}",
                content_hash=digest,
                published_at=armed.next_due_at,
                run_id=producer,
            )
            db.add(item)
            await db.flush()
            return item.id, digest

    # An already collected item can be selected again. It need not be owned by this Job.
    existing, old_hash = await stage(y, None)
    with tenant_scope(tenant):
        assert await task_trigger_service.tick(tenant, armed.next_due_at) == {"due": 1, "enqueued": 1, "failed": 0}
    async with async_session_maker() as db:
        run = (await db.scalars(select(TaskRun).filter_by(tenant_id=tenant, task_id=armed.task_id))).one()
        following = (await db.get(TaskTrigger, armed.trigger_id)).next_due_at
        assert following > armed.next_due_at
    staged = {}

    async def collect(source, *, run_id, **kwargs):
        assert source.tenant_id == tenant and run_id == run.job_id
        assert source.id in (x, y) and kwargs["analyze"] is False
        if source.id == y:
            return {"staged": 0, "content_hashes": [old_hash]}
        staged[x], new_hash = await stage(x, run_id)
        return {"staged": 1, "content_hashes": [new_hash]}

    boundary = AsyncMock(side_effect=collect)
    monkeypatch.setattr(ContentCollector, "collect_from_source", boundary)
    claim = await JobManager.claim_job(run.job_id, now=armed.next_due_at)
    assert claim is not None
    worker_receipt = await execute_job(claim, handle_task_run)
    assert _claimed_outcome(worker_receipt)["status"] == "done"
    assert sorted(call.args[0].id for call in boundary.await_args_list) == sorted((x, y))
    with workspace.scope():
        visible = await task_run_service.results(run.id)
        assert sorted((i["source_id"], i["id"]) for i in visible["items"]) == sorted([(x, staged[x]), (y, existing)])
        assert {s["source_id"]: s["staged_items"] for s in visible["sources"] if "staged_items" in s} == {x: 1, y: 0}
        receipt = await task_run_service.get_receipt(run.id)
        assert receipt.status == "done" and receipt.result["coverage"] == "complete"
        async with async_session_maker() as db:
            job_receipt = (await db.get(Job, run.job_id)).result
        if history in ("pruned", "other_source"):
            async with async_session_maker() as db, db.begin():
                older = await db.get(CollectedItem, existing)
                if history == "pruned":
                    # Ordinary removal of the earlier item after an otherwise successful run.
                    await db.delete(older)
                else:
                    # Model a synthetic history correction. The same row still exists in
                    # this tenant, but belongs to X, not the Y recorded in the receipt.
                    older.source_id = x
            with pytest.raises(LegacyMappingConflict, match="^receipt_history_drift$"):
                await reverse(schedule, expected_task_id=armed.task_id, worker_receipt=worker_receipt)
        elif history == "busy":
            async with async_session_maker() as db, db.begin():
                await db.scalar(select(CollectedItem.id).filter_by(tenant_id=tenant, id=existing).with_for_update())
                with pytest.raises(LegacyMappingConflict, match="^receipt_history_busy$"):
                    await reverse(schedule, expected_task_id=armed.task_id, worker_receipt=worker_receipt)
        else:
            assert await reverse(schedule, expected_task_id=armed.task_id, worker_receipt=worker_receipt) == following

        legacy = await schedule_rows.get(id=schedule)
        async with async_session_maker() as db:
            trigger = await db.get(TaskTrigger, armed.trigger_id)
            if history == "intact":
                assert legacy.is_active and legacy.next_run_at == following
                assert not trigger.enabled and trigger.next_due_at is None
            else:
                assert not legacy.is_active and legacy.next_run_at is None
                assert trigger.enabled and trigger.next_due_at == following
                await _admitted(armed, [x, y])
            assert (await db.get(CollectedItem, staged[x])).run_id == run.job_id
            older = await db.get(CollectedItem, existing)
            if history == "pruned":
                assert older is None
            else:
                expected_source = x if history == "other_source" else y
                assert older is not None and older.tenant_id == tenant and older.source_id == expected_source
                assert older.run_id is None
            assert (await db.scalars(select(Job.id).filter_by(tenant_id=tenant))).all() == [run.job_id]
            assert (await db.get(Job, run.job_id)).result == job_receipt
            assert (await db.scalars(select(TaskRun.id).filter_by(tenant_id=tenant))).all() == [run.id]
        assert await task_run_service.get_receipt(run.id) == receipt
        await _admitted(saved, [y])
