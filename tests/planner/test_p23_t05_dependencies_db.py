"""Inert, versioned task prerequisites using real PostgreSQL transactions and projections."""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.pii import encrypt_pii
from app.core.tenant_context import tenant_scope
from app.models import AgentScenario, CollectedItem, DigestRun, Source, TenantUser, WorkspaceRole
from app.models.planner import Task, TaskDependency, TaskPlanRevision, TaskRun, TaskTrigger
from app.services.commands.task_decisions import task_decision_service
from app.services.planner.canonical_tasks import CreateTask, UpdateTask, task_service
from app.services.planner.dependencies import DependencyChange, DependencyEdit, ResultPin, dependency_service
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.services.task_execution_plans import execution_plan_service

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _task(title, **values):
    return await task_service.create(CreateTask(title=title, **values))


def _edge(before, after, requires="success", operation="add", **kwargs):
    return DependencyChange(
        predecessor_id=before.id, successor_id=after.id, operation=operation, requires=requires, **kwargs
    )


def _edit(tasks, *changes):
    return DependencyEdit(expected_versions={task.id: task.version for task in tasks}, changes=list(changes))


async def test_atomic_draft_and_graph_edits(workspace):
    with workspace.scope():
        async with async_session_maker() as db:
            a = await task_service.create(CreateTask(title="A"), session=db)
            b = await task_service.create(CreateTask(title="B"), session=db)
            c = await task_service.create(CreateTask(title="C"), session=db)
            with pytest.raises(ValidationError, match="dependency_self_link"):
                _edge(a, a)
            with pytest.raises(ValidationError):
                DependencyChange(operation="add", successor_id=b.id, predecessor_id="proposal", requires="success")
            with pytest.raises(PlannerConflict, match="duplicate_dependency"):
                await dependency_service.apply(_edit([a, b], _edge(a, b), _edge(a, b)), session=db)
            with pytest.raises(PlannerConflict, match="dependency_cycle"):
                await dependency_service.apply(_edit([a, b, c], _edge(a, b), _edge(b, c), _edge(c, a)), session=db)
            assert await db.scalar(select(TaskDependency.id).where(TaskDependency.successor_id == b.id)) is None
            assert await dependency_service.apply(_edit([a, b], _edge(a, b)), session=db) == {b.id: 2}
            with pytest.raises(PlannerConflict, match="stale_version"):
                await dependency_service.apply(_edit([b, c], _edge(b, c)), session=db)
            b = await task_service.get(b.id, session=db)
            with pytest.raises(PlannerConflict, match="duplicate_dependency"):
                await dependency_service.apply(_edit([a, b], _edge(a, b)), session=db)
            with pytest.raises(PlannerConflict, match="dependency_cycle"):
                await dependency_service.apply(_edit([a, b, c], _edge(b, c), _edge(c, a)), session=db)
            assert (await dependency_service.inspect(c.id, session=db)).requirements == []
            # Only the final graph matters. Removing the first edge breaks the would-be cycle.
            await dependency_service.apply(
                _edit([a, b, c], _edge(b, c), _edge(c, a), _edge(a, b, None, "remove")), session=db
            )
            assert (await dependency_service.inspect(b.id, session=db)).requirements == []
            assert (await dependency_service.inspect(c.id, session=db)).state == "pending"
            await db.rollback()
        with pytest.raises(PlannerUnavailable):
            await task_service.get(a.id)


async def test_cycle_across_disjoint_concurrent_transactions(workspace):
    with workspace.scope():
        a, b, c, d = [await _task(name) for name in "ABCD"]
        await dependency_service.apply(_edit([a, b, c, d], _edge(a, b), _edge(c, d)))
        b, d = await task_service.get(b.id), await task_service.get(d.id)
        barrier = asyncio.Barrier(2)

        async def insert(before, after):
            async with async_session_maker() as db, db.begin():
                await db.connection()
                await barrier.wait()
                try:
                    await dependency_service.apply(_edit([before, after], _edge(before, after)), session=db)
                except PlannerConflict as error:
                    return str(error)
                return "inserted"

        results = await asyncio.wait_for(asyncio.gather(insert(b, c), insert(d, a)), timeout=15)
        assert sorted(results) == ["dependency_cycle", "inserted"]
        async with async_session_maker() as db:
            ids = await db.scalars(select(TaskDependency.id).where(TaskDependency.tenant_id == workspace.tenants[0].id))
            assert len(ids.all()) == 3


async def test_tenant_and_endpoint_authorization(workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope(1):
        foreign = await _task("Other workspace")
    with workspace.scope():
        private = await _task("Private")
        shared = await _task("Visible", visibility="workspace")
        for before, after in [(foreign, private), (private, foreign)]:
            with pytest.raises(PlannerUnavailable):
                await dependency_service.apply(_edit([before, after], _edge(before, after)))
        missing = foreign.model_copy(update={"id": 2**31 - 1})
        with pytest.raises(PlannerUnavailable):
            await dependency_service.apply(_edit([missing, shared], _edge(missing, shared)))
        with pytest.raises(PlannerConflict, match="dependency_versions_required"):
            await dependency_service.apply(_edit([private], _edge(private, shared)))
        async with async_session_maker() as db, db.begin():
            with pytest.raises(IntegrityError):
                async with db.begin_nested():
                    db.add(
                        TaskDependency(
                            tenant_id=tenant, successor_id=private.id, predecessor_id=foreign.id, requires="success"
                        )
                    )
                    await db.flush()
            role_id = await db.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "owner"))
            await db.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == tenant, TenantUser.user_id == workspace.other_user.id)
                .values(role_id=role_id)
            )
        await dependency_service.apply(_edit([private, shared], _edge(private, shared)))

    with tenant_scope(tenant), permission_scope(workspace.other_user, member_grants=workspace_grants("owner")):
        blocked = await dependency_service.inspect(shared.id)
        assert blocked.state == "unavailable"
        assert blocked.requirements[0].predecessor_id is None
        shared = await task_service.get(shared.id)
        with pytest.raises(PlannerUnavailable):
            await dependency_service.apply(_edit([private, shared], _edge(private, shared, None, "remove")))
        with pytest.raises(PlannerUnavailable):
            await dependency_service.apply(_edit([private, shared], _edge(shared, private)))


async def test_deletion_retains_blocker_and_recurrence_keeps_occurrences_separate(workspace):
    with workspace.scope():
        parent = await _task("Parent")
        before = await _task("Child", parent_id=parent.id)
        after = await _task("Recurring", due_date=date(2099, 1, 1), recurrence="FREQ=DAILY")
        await dependency_service.apply(_edit([before, after], _edge(before, after)))
        assert (await task_service.get(before.id)).parent_id == parent.id
        async with async_session_maker() as db, db.begin():
            await db.execute(update(Task).where(Task.id == before.id).values(deleted_at=datetime.now(timezone.utc)))
        for hard_delete in (False, True):
            if hard_delete:
                async with async_session_maker() as db, db.begin():
                    await db.execute(delete(Task).where(Task.id == parent.id))
            report = await dependency_service.inspect(after.id)
            assert report.state == "unavailable"
            assert report.requirements[0].reason == "prerequisite_unavailable"
            assert report.requirements[0].predecessor_id is None
        # These are inert occurrence links, not execution or recurrence policy.
        completion = await task_service.complete(after.id, after.version + 1)
        assert (await dependency_service.inspect(completion.next_task.id)).requirements == []
        assert (await dependency_service.inspect(after.id)).state == "unavailable"


async def test_visibility_does_not_grant_mutation_at_either_end(workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        visible = await _task("Visible only", visibility="workspace")
        assigned = await _task("Assigned", assignee_id=workspace.other_user.id)
    async with async_session_maker() as db, db.begin():
        analyst = await db.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "analyst"))
        await db.execute(
            update(TenantUser)
            .where(TenantUser.tenant_id == tenant, TenantUser.user_id == workspace.other_user.id)
            .values(role_id=analyst)
        )
    with tenant_scope(tenant), permission_scope(workspace.other_user, member_grants=workspace_grants("analyst")):
        assert (await task_service.get(visible.id)).id == visible.id
        for before, after in [(visible, assigned), (assigned, visible)]:
            with pytest.raises(PermissionError, match="task_update_denied"):
                await dependency_service.apply(_edit([before, after], _edge(before, after)))


@pytest.mark.parametrize(
    ("outcome", "dispatch_state", "return_state"),
    [("accepted", "satisfied", "skipped"), ("rejected", "denied", "satisfied")],
)
async def test_parallel_join_and_actual_decision(workspace, outcome, dispatch_state, return_state):
    with workspace.scope():
        stock, payment, approval, dispatch, refund = [
            await _task(name) for name in ("Stock", "Payment", "Approval", "Dispatch", "Refund")
        ]
        versions = await dependency_service.apply(
            _edit([stock, payment, approval], _edge(stock, approval), _edge(payment, approval))
        )
        assert versions == {approval.id: approval.version + 1}
        for task in stock, payment:
            assert (await dependency_service.inspect(task.id)).state == "satisfied"
            assert (await dependency_service.inspect(approval.id)).state == "pending"
            await task_service.complete(task.id, task.version)
        assert (await dependency_service.inspect(approval.id)).state == "satisfied"
        approval = await task_service.get(approval.id)
        reference = await task_decision_service.propose(
            approval.id,
            expected_version=approval.version,
            reviewer_id=workspace.user.id,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            reason="Check stock and payment",
        )
        decision_id = int(reference.removeprefix("local:"))
        await dependency_service.apply(
            _edit(
                [approval, dispatch, refund],
                _edge(approval, dispatch, "accepted", decision_id=decision_id),
                _edge(approval, refund, "rejected", decision_id=decision_id),
            )
        )
        assert (await dependency_service.inspect(dispatch.id)).state == "pending"
        preview = await task_decision_service.preview(approval.id, reference, outcome=outcome)
        await task_decision_service.decide(approval.id, confirmation=preview["confirmation"], reason="Reviewed")
        assert (await dependency_service.inspect(dispatch.id)).state == dispatch_state
        assert (await dependency_service.inspect(refund.id)).state == return_state
        await task_service.update(
            approval.id, UpdateTask(expected_version=approval.version, scope="occurrence", title="Changed")
        )
        assert (await dependency_service.inspect(dispatch.id)).state == "unavailable"
        async with async_session_maker() as db:
            for model in TaskRun, TaskTrigger:
                assert await db.scalar(select(model.id).where(model.tenant_id == workspace.tenants[0].id)) is None


async def _run(workspace, task, plan, source_id):
    tenant = workspace.tenants[0].id
    async with async_session_maker() as db, db.begin():
        item = CollectedItem(tenant_id=tenant, source_id=source_id, content_hash=uuid4().hex, text="private content")
        db.add(item)
        await db.flush()
        run = TaskRun(
            tenant_id=tenant,
            task_id=task.id,
            revision=1,
            principal_id=workspace.user.id,
            manual_actor_id=workspace.user.id,
            request_key=uuid4().hex,
            fingerprint=uuid4().hex,
            status="done",
            effective_at=datetime.now(timezone.utc),
            admitted_inputs_encrypted=encrypt_pii(json.dumps({"plan": plan, "resources": []})),
            checkpoint_encrypted=encrypt_pii("private checkpoint"),
            result={
                "artifacts": {"collect": [{"kind": "collected", "id": item.id, "source_ids": [source_id]}]},
                "coverage": "complete",
                "steps": {"collect": {"status": "done", "count": 1}},
            },
        )
        db.add(run)
        await db.flush()
        return ResultPin(revision=1, run_id=run.id, artifact_id=item.id)


def _collection_plan(source):
    return {
        "version": 1,
        "bindings": [
            {"name": "vk", "capability": "vk.posts.read", "resource_id": source, "vk_access": {"mode": "api"}}
        ],
        "steps": [
            {
                "name": "collect",
                "operation": "social.collect",
                "bindings": ["vk"],
                "window": {"type": "rolling", "days": 7},
            }
        ],
    }


@pytest.mark.parametrize("loss", ["stale_plan", "deleted_artifact", "deleted_run", "tombstone", "partial"])
async def test_previous_result_is_exact_authorized_and_rechecked(workspace, vk_sources, loss):
    source = vk_sources[0]
    plan = _collection_plan(source)
    with workspace.scope():
        previous, other, successor = [await _task(name) for name in ("Previous", "Other", "Successor")]
        for task in previous, other:
            await execution_plan_service.publish(task.id, task.version, json.dumps(plan))
        previous, other = await task_service.get(previous.id), await task_service.get(other.id)
        first = await _run(workspace, previous, plan, source)
        latest = await _run(workspace, previous, plan, source)
        mismatched = await _run(workspace, other, plan, source)
        await dependency_service.apply(_edit([previous, successor], _edge(previous, successor, "collected")))
        successor = await task_service.get(successor.id)
        pending = await dependency_service.inspect(successor.id)
        assert pending.state == "pending" and pending.requirements[0].resolved is None
        assert pending.requirements[0].requires == "collected"

        def bind(pin, kind="collected"):
            return _edit([previous, successor], _edge(previous, successor, kind, "edit", pin=pin))

        for pin in (
            mismatched,
            first.model_copy(update={"artifact_id": latest.artifact_id}),
            first.model_copy(update={"revision": 2}),
        ):
            with pytest.raises(PlannerUnavailable, match="dependency_input_unavailable"):
                await dependency_service.apply(bind(pin))
        with pytest.raises(PlannerUnavailable):
            await dependency_service.apply(bind(first, "analysis"))
        assert (await dependency_service.inspect(successor.id)).state == "pending"
        await dependency_service.apply(bind(first))
        report = await dependency_service.inspect(successor.id)
        assert report.state == "satisfied"
        assert report.requirements[0].resolved.model_dump() == {
            "task_id": previous.id,
            "kind": "collected",
            **first.model_dump(),
        }
        assert "private" not in report.model_dump_json() and "checkpoint" not in report.model_dump_json()

    with workspace.scope(grants=frozenset(grant for grant in workspace_grants("owner") if grant[0] != "source")):
        denied = await dependency_service.inspect(successor.id)
        assert denied.state == "unavailable" and denied.requirements[0].resolved is None
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            await db.execute(update(Source).where(Source.id == source).values(is_active=False))
        assert (await dependency_service.inspect(successor.id)).state == "unavailable"
        async with async_session_maker() as db, db.begin():
            await db.execute(update(Source).where(Source.id == source).values(is_active=True))
        assert (await dependency_service.inspect(successor.id)).state == "satisfied"

        if loss == "stale_plan":
            plan["steps"][0]["window"]["days"] = 3
            await execution_plan_service.publish(previous.id, previous.version, json.dumps(plan))
        else:
            async with async_session_maker() as db, db.begin():
                if loss == "deleted_artifact":
                    await db.execute(delete(CollectedItem).where(CollectedItem.id == first.artifact_id))
                elif loss == "deleted_run":
                    await db.execute(delete(TaskRun).where(TaskRun.id == first.run_id))
                elif loss == "tombstone":
                    await db.execute(
                        update(CollectedItem)
                        .where(CollectedItem.id == first.artifact_id)
                        .values(selection_status="deleted", text=None)
                    )
                else:
                    run = await db.get(TaskRun, first.run_id)
                    run.result = {**run.result, "coverage": "partial"}
        missing = await dependency_service.inspect(successor.id)
        assert missing.state == "unavailable" and missing.requirements[0].resolved is None


@pytest.mark.parametrize("loss", ["missing", "empty", "malformed", "ambiguous", "unauthorized", "grant"])
async def test_digest_requires_authorized_sources_on_bind_and_read(workspace, vk_sources, loss):
    tenant = workspace.tenants[0].id
    source, foreign = vk_sources
    with workspace.scope():
        previous, successor, other = [await _task(name) for name in ("Digest", "Successor", "Other")]
        # Historical social.digest receipts can still be read, although the editor
        # no longer authors these plans. Seed the receipt without running a provider.
        async with async_session_maker() as db, db.begin():
            scenario = AgentScenario(tenant_id=tenant, name="Historical digest", base_prompt="Summarize")
            digest = DigestRun(
                tenant_id=tenant,
                period="custom",
                period_start=date.today(),
                period_end=date.today(),
                channel="web",
                status="built",
                content="private digest",
            )
            db.add_all([scenario, digest])
            await db.flush()
            plan = _collection_plan(source)
            plan["steps"].extend(
                [
                    {
                        "name": "analyze",
                        "operation": "social.analyze",
                        "inputs": {"posts": ["collect"]},
                        "scenario_id": scenario.id,
                    },
                    {
                        "name": "digest",
                        "operation": "social.digest",
                        "inputs": {"analysis": ["analyze"]},
                        "scenario_id": scenario.id,
                    },
                ]
            )
            db.add(
                TaskPlanRevision(
                    tenant_id=tenant,
                    task_id=previous.id,
                    revision=1,
                    definition_encrypted=encrypt_pii(json.dumps({"plan": plan})),
                )
            )
        receipt = await _run(workspace, previous, plan, source)
        pin = receipt.model_copy(update={"artifact_id": digest.id})
        ref = {"kind": "digest", "id": digest.id, "source_ids": [source]}

        async def set_refs(refs):
            async with async_session_maker() as db, db.begin():
                original = await db.scalar(select(TaskRun.result).where(TaskRun.id == receipt.run_id))
                result = {**original, "artifacts": {**original["artifacts"], "digest": refs}}
                # ORM dirty checking treats [1.0] and [1] as equal. Force a JSON write
                # and verify the stored representation before testing authorization.
                await db.execute(update(TaskRun).where(TaskRun.id == receipt.run_id).values(result=result))
                stored = await db.scalar(select(TaskRun.result).where(TaskRun.id == receipt.run_id))
                assert json.dumps(stored["artifacts"]["digest"], sort_keys=True) == json.dumps(refs, sort_keys=True)

        def bind(target):
            return _edit([previous, target], _edge(previous, target, "digest", pin=pin))

        await set_refs([ref])
        await dependency_service.apply(bind(successor))
        report = await dependency_service.inspect(successor.id)
        assert report.state == "satisfied"
        assert report.requirements[0].resolved.model_dump() == {
            "task_id": previous.id,
            "kind": "digest",
            **pin.model_dump(),
        }
        assert "private digest" not in report.model_dump_json()

        if loss == "grant":
            async with async_session_maker() as db, db.begin():
                await db.execute(update(Source).where(Source.id == source).values(is_active=False))
        else:
            missing = {"kind": "digest", "id": digest.id}
            await set_refs(
                {
                    "missing": [missing],
                    "empty": [{**ref, "source_ids": []}],
                    "malformed": [{**ref, "source_ids": [float(source)]}],
                    "ambiguous": [ref, missing],
                    "unauthorized": [{**ref, "source_ids": [source, foreign]}],
                }[loss]
            )
        with pytest.raises(PlannerUnavailable, match="dependency_input_unavailable"):
            await dependency_service.apply(bind(other))
        blocked = await dependency_service.inspect(successor.id)
        assert blocked.state == "unavailable" and blocked.requirements[0].resolved is None
