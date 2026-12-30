"""Real dependency edits, confirmed one-shot admissions and queue recovery on PostgreSQL."""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text, update

from app.core.database import async_session_maker
from app.core.pii import decrypt_pii, encrypt_pii
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _execute_claimed
from app.models import CollectedItem, Job, Source, TenantUser, UnifiedMessage, WorkspaceConnectionSecret
from app.models.managers.job_manager import JobManager
from app.models.planner import Task, TaskRun, TaskTrigger
from app.services import task_run_operations
from app.services.commands.task_decisions import task_decision_service
from app.services.planner.canonical_tasks import CreateTask, UpdateTask, task_service
from app.services.planner.dependencies import DependencyChange, DependencyEdit, ResultPin, dependency_service
from app.services.planner.tasks import PlannerConflict
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from app.services.task_run_prerequisites import activation_for, activation_service
from app.services.task_run_triggers import task_trigger_service
from app.utils.crypto import encrypt_secret
from tests.jobs.test_p22_t03_execution_plan_db import _connection, _vk_collect
from tests.shared.execution_plan_payloads import mail_plan

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _publish(plan, title="Successor"):
    task = await task_service.create(CreateTask(title=title))
    await execution_plan_service.publish(task.id, task.version, json.dumps(plan))
    return await task_service.get(task.id)


async def _link(task, *parents):
    changes, versions = [], {task.id: task.version}
    for parent, requirements in parents:
        versions[parent.id] = parent.version
        changes.append(
            DependencyChange(operation="add", successor_id=task.id, predecessor_id=parent.id, **requirements)
        )
    await dependency_service.apply(DependencyEdit(expected_versions=versions, changes=changes))
    return await task_service.get(task.id)


async def _tick(workspace, now=None):
    tenant = workspace.tenants[0].id
    with tenant_scope(tenant):
        return await task_trigger_service.tick(tenant, now or datetime.now(timezone.utc))


async def _runs(*tasks):
    async with async_session_maker() as db:
        return list(
            await db.scalars(select(TaskRun).where(TaskRun.task_id.in_([t.id for t in tasks])).order_by(TaskRun.id))
        )


@pytest.mark.parametrize("already_complete", [False, True])
async def test_manual_launch_never_activates_linked_drafts(workspace, already_complete):
    plan = mail_plan(*await _connection(workspace))
    with workspace.scope():
        before = await task_service.create(CreateTask(title="Review"))
        after = await _link(await _publish(plan), (before, {"requires": "success"}))
        if already_complete:
            await task_service.complete(before.id, before.version)
        with pytest.raises(TaskRunAdmissionError, match="activation_required"):
            await task_run_service.admit_manual(after.id, expected_revision=1, request_key="ordinary")
        with pytest.raises(TaskRunAdmissionError, match="activation_required"):
            await task_run_service.publish_and_admit_manual(
                after.id, expected_version=after.version, raw_json=json.dumps(plan), request_key="publish"
            )
        assert (await execution_plan_service.get_reference(after.id)).revision == 1
    await _tick(workspace)
    assert not await _runs(after)


async def test_schedule_save_is_inert_and_existing_due_cursor_cannot_bypass_links(workspace):
    plan = mail_plan(*await _connection(workspace))
    plan["trigger"] = {"type": "schedule", "cron": "* * * * *", "timezone": "UTC"}
    with workspace.scope():
        before = await task_service.create(CreateTask(title="Review"))
        after = await _publish(plan)
        trigger = await task_trigger_service.configure(
            after.id, revision=1, expected_version=after.version, enabled=True
        )
        after = await _link(await task_service.get(after.id), (before, {"requires": "success"}))
        await task_service.complete(before.id, before.version)
    await asyncio.gather(*(_tick(workspace, trigger.next_due_at) for _ in range(2)))
    assert not await _runs(after)
    with workspace.scope():
        saved = await task_trigger_service.configure(after.id, revision=1, expected_version=after.version, enabled=True)
        assert not saved.enabled and saved.next_due_at is None
    async with async_session_maker() as db:
        assert not (await db.get(TaskTrigger, trigger.trigger_id)).enabled


async def _confirm(task, operation="activate"):
    preview = await activation_service.preview(task.id, operation)
    return await activation_service.confirm(task.id, operation, preview["confirmation"])


async def _reason(task):
    return (await activation_service.status(task.id))["reason"]


async def _dispatch(run):
    job = await JobManager.claim_job(run.job_id)
    assert job and job.task_run_id == run.id
    return (await _execute_claimed(job))["status"]


async def _mail(workspace, monkeypatch):
    connection, pin = await _connection(workspace)
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(WorkspaceConnectionSecret)
            .where(WorkspaceConnectionSecret.connection_id == connection)
            .values(secret_encrypted=encrypt_secret("synthetic"))
        )
    calls = []

    def read(provider, login, password, folder, limit, criteria):
        assert (provider, login, password, folder) == ("mailru_mail", "synthetic@example.invalid", "synthetic", "INBOX")
        calls.append(folder)
        return [
            (42, 1, "sender@example.invalid", "", "Header", datetime.now(timezone.utc), "<1@example.invalid>", None)
        ]

    monkeypatch.setattr(task_run_operations, "_read_folder", read)
    return mail_plan(connection, pin), calls


@pytest.mark.parametrize("outcome", ["accepted", "rejected"])
async def test_parallel_decision_join_restart_and_single_delivery(workspace, monkeypatch, outcome):
    plan, calls = await _mail(workspace, monkeypatch)
    read = {**plan, "steps": plan["steps"][:2]}
    success = {"requires": "success"}
    with workspace.scope():
        root = await task_service.create(CreateTask(title="Collect"))
        approval = await task_service.create(CreateTask(title="Review"))
        proposal = await task_decision_service.propose(
            approval.id,
            expected_version=approval.version,
            reviewer_id=workspace.user.id,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            reason="Review branch",
        )
        left = await _link(await _publish(read, "Independent"), (root, success))
        branches = {}
        for choice in ("accepted", "rejected"):
            branches[choice] = await _link(
                await _publish(read, choice),
                (root, success),
                (approval, {"requires": choice, "decision_id": int(proposal.split(":")[1])}),
            )
        right = branches[outcome]
        skipped = branches["rejected" if outcome == "accepted" else "accepted"]
        join = await _link(await _publish(plan, "Deliver"), (left, success), (right, success), (skipped, success))
        for task in (left, right, skipped, join):
            await _confirm(task)
        await asyncio.gather(*(task_service.complete(root.id, root.version) for _ in range(2)))
    await asyncio.gather(_tick(workspace), _tick(workspace))
    (first,) = await _runs(left, right, skipped, join)
    assert first.task_id == left.id and await _dispatch(first) == "done"
    assert calls == ["INBOX"]
    await _tick(workspace)
    assert not await _runs(right, skipped, join)
    with workspace.scope():
        assert await _reason(right) == "approval_pending"
        preview = await task_decision_service.preview(approval.id, proposal, outcome=outcome)
        await task_decision_service.decide(approval.id, confirmation=preview["confirmation"], reason="Reviewed")
    await asyncio.gather(_tick(workspace), _tick(workspace))
    (second,) = await _runs(right, skipped, join)
    assert second.task_id == right.id
    with workspace.scope():
        assert await _reason(skipped) == ("branch_not_taken" if outcome == "accepted" else "approval_denied")
    assert await _dispatch(second) == "done"
    await asyncio.gather(_tick(workspace), _tick(workspace))
    (result,) = await _runs(join)
    # Restart after admission must keep the exact Job. Force a real transaction
    # rollback after a committed read and before the local sink can commit.
    await _tick(workspace)

    def interrupt(_mapper, connection, message):
        if message.tenant_id == workspace.tenants[0].id:
            connection.execute(text("DO $$ BEGIN RAISE EXCEPTION 'interrupted' USING ERRCODE = '40001'; END $$"))

    event.listen(UnifiedMessage, "after_insert", interrupt)
    try:
        assert await _dispatch(result) == "pending"
    finally:
        event.remove(UnifiedMessage, "after_insert", interrupt)
    async with async_session_maker() as db, db.begin():
        pending = await db.get(TaskRun, result.id)
        assert pending.checkpoint_encrypted and set(pending.result["steps"]) == {"read", "group"}
        assert (
            await db.scalar(select(UnifiedMessage.id).where(UnifiedMessage.tenant_id == workspace.tenants[0].id))
            is None
        )
        (await db.get(Job, result.job_id)).run_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await _tick(workspace)
    assert await _dispatch(result) == "done"
    await asyncio.gather(_tick(workspace), _tick(workspace))
    assert calls == ["INBOX"] * 3
    rows = await _runs(left, right, skipped, join)
    assert [(r.id, r.job_id, r.status) for r in rows] == [(r.id, r.job_id, "done") for r in (first, second, result)]
    async with async_session_maker() as db:
        assert (
            len(
                list(
                    await db.scalars(
                        select(UnifiedMessage.id).where(UnifiedMessage.tenant_id == workspace.tenants[0].id)
                    )
                )
            )
            == 1
        )
    with workspace.scope():
        with pytest.raises(PlannerConflict):
            await activation_service.preview(join.id, "retry")
        with pytest.raises(TaskRunAdmissionError, match="activation_changed"):
            await task_run_service.admit_manual(join.id, expected_revision=1, request_key="repeat")


async def test_pause_retry_cancel_and_versioned_consent(workspace):
    plan = mail_plan(*await _connection(workspace))
    with workspace.scope():
        predecessor = await task_service.create(CreateTask(title="Check"))
        successor = await _link(await _publish(plan), (predecessor, {"requires": "success"}))
        cancel = await _link(await _publish(plan), (predecessor, {"requires": "success"}))
        stale = await activation_service.preview(successor.id, "activate")
        with pytest.raises(PlannerConflict):
            await activation_service.confirm(cancel.id, "activate", stale["confirmation"])
        await _confirm(successor)
        with pytest.raises(PlannerConflict):
            await activation_service.confirm(successor.id, "activate", stale["confirmation"])
        await _confirm(successor, "pause")
        await _confirm(cancel)
        await _confirm(cancel, "cancel")
        await task_service.complete(predecessor.id, predecessor.version)
        assert await _reason(successor) == "paused"
        assert await _reason(cancel) == "cancelled"
    await _tick(workspace)
    assert not await _runs(successor, cancel)
    with workspace.scope():
        await _confirm(successor, "retry")
        current = await task_service.get(successor.id)
        await execution_plan_service.publish(successor.id, current.version, json.dumps(plan))
    await _tick(workspace)
    assert not await _runs(successor, cancel)
    with workspace.scope():
        assert await _reason(successor) == "activation_changed"
        await _confirm(successor, "retry")
        receipt = await task_run_service.admit_manual(successor.id, expected_revision=2, request_key="current")
        assert receipt.job_id and receipt.revision == 2
        await task_run_service.cancel_run(successor.id, receipt.run_id)
    await _tick(workspace)
    (cancelled,) = await _runs(successor, cancel)
    assert cancelled.status == "cancelled"


@pytest.mark.parametrize("operation", ["activate", "retry"])
@pytest.mark.parametrize("after_preview", [False, True])
async def test_cancelled_predecessor_blocks_activation_and_retry(workspace, operation, after_preview):
    plan = mail_plan(*await _connection(workspace))
    plan["trigger"] = {"type": "schedule", "cron": "* * * * *", "timezone": "UTC"}
    with workspace.scope():
        parent = await task_service.create(CreateTask(title="Predecessor"))
        child = await _link(await _publish(plan), (parent, {"requires": "success"}))
        if operation == "retry":
            await _confirm(child)
            await _confirm(child, "pause")
        version = (await task_service.get(child.id)).version
        if after_preview:
            preview = await activation_service.preview(child.id, operation)
            assert preview["reason"] == "prerequisite_pending"
        await task_service.update(
            parent.id, UpdateTask(expected_version=parent.version, scope="occurrence", status="cancelled")
        )
        if after_preview:
            with pytest.raises(PlannerConflict, match="predecessor_cancelled"):
                await activation_service.confirm(child.id, operation, preview["confirmation"])
        with pytest.raises(PlannerConflict, match="predecessor_cancelled"):
            await activation_service.preview(child.id, operation)
        card = await activation_service.status(child.id)
        assert card["reason"] == "predecessor_cancelled"
        assert card["operations"] == (("cancel",) if operation == "retry" else ())
    await _tick(workspace, datetime.now(timezone.utc) + timedelta(minutes=5))
    assert not await _runs(child)
    async with async_session_maker() as db:
        task = await db.get(Task, child.id)
        assert task.version == version
        active = await activation_for(db, task)
        if operation == "retry":
            assert active.state == "paused" and active.task_version == version and active.run_id is None
        else:
            assert active is None
        trigger = await db.scalar(select(TaskTrigger).where(TaskTrigger.task_id == child.id))
        assert trigger is None or (not trigger.enabled and trigger.next_due_at is None)


async def test_cancelled_predecessor_does_not_block_pause_or_cancel(workspace):
    plan = mail_plan(*await _connection(workspace))
    with workspace.scope():
        parent = await task_service.create(CreateTask(title="Predecessor"))
        child = await _link(await _publish(plan), (parent, {"requires": "success"}))
        await _confirm(child)
        await task_service.update(
            parent.id, UpdateTask(expected_version=parent.version, scope="occurrence", status="cancelled")
        )
        assert (await activation_service.status(child.id))["operations"] == ("pause", "cancel")
        assert await _confirm(child, "pause") == "paused"
        assert (await activation_service.status(child.id))["operations"] == ("cancel",)
        assert await _confirm(child, "cancel") == "cancelled"
    await _tick(workspace)
    assert not await _runs(child)


async def test_pending_sibling_cannot_mask_cancelled_branch(workspace):
    plan = mail_plan(*await _connection(workspace))
    success = {"requires": "success"}
    with workspace.scope():
        root = await task_service.create(CreateTask(title="Pending"))
        branch = await _link(await _publish(plan, "Branch"), (root, success))
        await _confirm(branch)
        branch = await task_service.get(branch.id)
        join = await _link(await _publish(plan, "Join"), (root, success), (branch, success))
        preview = await activation_service.preview(join.id, "activate")
        assert preview["reason"] == "prerequisite_pending"
        await _confirm(branch, "cancel")
        assert await activation_service.status(join.id) == {"reason": "predecessor_cancelled", "operations": ()}
        with pytest.raises(PlannerConflict, match="predecessor_cancelled"):
            await activation_service.confirm(join.id, "activate", preview["confirmation"])
    await _tick(workspace)
    assert not await _runs(branch, join)


async def test_confirmed_schedule_holds_due_until_matching_occurrence(workspace):
    plan = mail_plan(*await _connection(workspace))
    plan["trigger"] = {"type": "schedule", "cron": "* * * * *", "timezone": "UTC"}
    with workspace.scope():
        first = await task_service.create(CreateTask(title="Daily", due_date=date(2099, 1, 1), recurrence="FREQ=DAILY"))
        second = (await task_service.complete(first.id, first.version)).next_task
        task = await _link(await _publish(plan), (second, {"requires": "success"}))
        await _confirm(task)
        with pytest.raises(TaskRunAdmissionError, match="activation_changed"):
            await task_run_service.admit_manual(task.id, expected_revision=1, request_key="early")
    async with async_session_maker() as db:
        due = await db.scalar(select(TaskTrigger.next_due_at).where(TaskTrigger.task_id == task.id))
    await _tick(workspace, due)
    assert not await _runs(task)
    with workspace.scope():
        await task_service.complete(second.id, second.version)
    await asyncio.gather(*(_tick(workspace, due + timedelta(minutes=2)) for _ in range(2)))
    await _tick(workspace, due + timedelta(hours=1))
    (run,) = await _runs(task)
    assert run.occurrence_at == due and run.trigger_id is not None


async def _artifact(workspace, task, source, plan, *, coverage="complete", status="done"):
    tenant = workspace.tenants[0].id
    async with async_session_maker() as db, db.begin():
        item = CollectedItem(tenant_id=tenant, source_id=source, content_hash=uuid4().hex, text="Synthetic")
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
            status=status,
            effective_at=datetime.now(timezone.utc),
            admitted_inputs_encrypted=encrypt_pii(json.dumps({"plan": plan, "resources": []})),
            result={
                "coverage": coverage,
                "artifacts": {"collect": [{"kind": "collected", "id": item.id, "source_ids": [source]}]},
            },
        )
        db.add(run)
        await db.flush()
        return ResultPin(revision=1, run_id=run.id, artifact_id=item.id)


@pytest.mark.parametrize("loss", ["source", "revision", "successor", "membership"])
async def test_exact_pin_and_rights_rechecked_at_effect(workspace, vk_sources, monkeypatch, loss):
    plan, calls = await _mail(workspace, monkeypatch)
    source = vk_sources[0]
    social = json.loads(_vk_collect(source))
    with workspace.scope():
        producer = await _publish(social)
        pin = await _artifact(workspace, producer, source, social)
        other = await _artifact(workspace, producer, source, social)
        after = await _link(await _publish(plan), (producer, {"requires": "collected", "pin": pin}))
        unbound = await _link(await _publish(plan), (producer, {"requires": "collected"}))
        await _confirm(after)
        await _confirm(unbound)
    await _tick(workspace)
    (run,) = await _runs(after, unbound)
    assert run.task_id == after.id and pin.run_id != other.run_id
    snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
    assert snapshot["prerequisites"][0]["pin"] == {"task_id": producer.id, "kind": "collected", **pin.model_dump()}
    with workspace.scope():
        assert await _reason(unbound) == "result_required"
        if loss == "revision":
            await execution_plan_service.publish(producer.id, producer.version, json.dumps(social))
        elif loss == "successor":
            current = await task_service.get(after.id)
            await execution_plan_service.publish(after.id, current.version, json.dumps(plan))
        else:
            async with async_session_maker() as db, db.begin():
                if loss == "source":
                    (await db.get(Source, source)).is_active = False
                else:
                    await db.execute(
                        update(TenantUser)
                        .where(TenantUser.tenant_id == workspace.tenants[0].id, TenantUser.user_id == workspace.user.id)
                        .values(role_id=workspace.viewer_role)
                    )
    assert await _dispatch(run) == "failed" and calls == []
    await _tick(workspace)
    assert len(await _runs(after, unbound)) == 1
    if loss == "source":
        async with async_session_maker() as db, db.begin():
            (await db.get(Source, source)).is_active = True
        with workspace.scope():
            await _confirm(after, "retry")
        await _tick(workspace)
        failed, retried = await _runs(after)
        assert failed.id == run.id and failed.status == "failed"
        assert await _dispatch(retried) == "done" and calls == ["INBOX"]


@pytest.mark.parametrize("failure", ["failed", "partial", "stale", "cancelled"])
async def test_completion_does_not_override_bad_predecessor(workspace, vk_sources, failure):
    plan = mail_plan(*await _connection(workspace))
    source = vk_sources[0]
    social = json.loads(_vk_collect(source))
    with workspace.scope():
        producer = await _publish(social)
        successor = await _link(await _publish(plan), (producer, {"requires": "success"}))
        await _confirm(successor)
        await _artifact(workspace, producer, source, social)
        await _artifact(
            workspace,
            producer,
            source,
            social,
            status="failed" if failure == "failed" else "done",
            coverage="partial" if failure == "partial" else "complete",
        )
        if failure == "stale":
            await execution_plan_service.publish(producer.id, producer.version, json.dumps(social))
        if failure == "cancelled":
            async with async_session_maker() as db, db.begin():
                (await db.get(Task, producer.id)).status = "cancelled"
        else:
            await task_service.complete(producer.id, (await task_service.get(producer.id)).version)
    await _tick(workspace)
    assert not await _runs(successor)
    with workspace.scope():
        assert (
            await _reason(successor)
            == {
                "failed": "predecessor_failed",
                "partial": "predecessor_partial",
                "stale": "prerequisite_unavailable",
                "cancelled": "predecessor_cancelled",
            }[failure]
        )


async def test_activation_uses_workspace_schedule_capacity(workspace, monkeypatch):
    from app.core.config import settings
    from app.models import Tenant
    from app.services.execution_plan_contracts import ExecutionPlanError

    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    plan = mail_plan(*await _connection(workspace))
    plan["trigger"] = {"type": "schedule", "cron": "* * * * *", "timezone": "UTC"}
    async with async_session_maker() as db, db.begin():
        (await db.get(Tenant, workspace.tenants[0].id)).plan = "starter"
    with workspace.scope():
        before = await task_service.create(CreateTask(title="Review"))
        after = await _link(await _publish(plan), (before, {"requires": "success"}))
        for _ in range(3):
            task = await _publish(plan)
            await task_trigger_service.configure(task.id, revision=1, expected_version=task.version, enabled=True)
        with pytest.raises(ExecutionPlanError, match="workspace_task_limit"):
            await _confirm(after)
        assert await _reason(after) == "activation_required"
    assert not await _runs(after)


@pytest.mark.parametrize("outcome", ["accepted", "rejected", "cancelled", "stale"])
async def test_join_ignores_only_decision_excluded_unconfirmed_draft(workspace, outcome):
    plan = mail_plan(*await _connection(workspace))
    with workspace.scope():
        complete = await task_service.create(CreateTask(title="Independent"))
        approval = await task_service.create(CreateTask(title="Review"))
        proposal = await task_decision_service.propose(
            approval.id,
            expected_version=approval.version,
            reviewer_id=workspace.user.id,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            reason="Review branch",
        )
        draft = await _link(
            await _publish(plan, "Unconfirmed branch"),
            (
                approval,
                {
                    "requires": "accepted" if outcome == "rejected" else "rejected",
                    "decision_id": int(proposal.split(":")[1]),
                },
            ),
        )
        join = await _link(
            await _publish(plan, "Join"), (complete, {"requires": "success"}), (draft, {"requires": "success"})
        )
        await _confirm(join)
        await task_service.complete(complete.id, complete.version)
    await _tick(workspace)
    assert not await _runs(draft, join)
    with workspace.scope():
        choice = "rejected" if outcome == "rejected" else "accepted"
        preview = await task_decision_service.preview(approval.id, proposal, outcome=choice)
        await task_decision_service.decide(approval.id, confirmation=preview["confirmation"], reason="Reviewed")
        if outcome in {"cancelled", "stale"}:
            async with async_session_maker() as db, db.begin():
                task = await db.get(Task, approval.id)
                if outcome == "cancelled":
                    task.status = "cancelled"
                else:
                    task.version += 1
    await asyncio.gather(_tick(workspace), _tick(workspace))
    with workspace.scope():
        if outcome in {"accepted", "rejected"}:
            assert await _reason(draft) == "activation_required"
        else:
            reason = "predecessor_cancelled" if outcome == "cancelled" else "prerequisite_unavailable"
            assert await activation_service.status(draft.id) == {"reason": reason, "operations": ()}
        async with async_session_maker() as db:
            assert await activation_for(db, await db.get(Task, draft.id)) is None
    if outcome in {"accepted", "rejected"}:
        (run,) = await _runs(draft, join)
        assert run.task_id == join.id
    else:
        assert not await _runs(draft, join)


@pytest.mark.parametrize("automated", [True, False])
async def test_manual_completion_cannot_reuse_run_before_linking(workspace, monkeypatch, automated):
    plan, calls = await _mail(workspace, monkeypatch)
    success = {"requires": "success"}
    with workspace.scope():
        gate = await task_service.create(CreateTask(title="Still pending"))
        if automated:
            branch = await _publish(plan, "Previously run")
            await task_run_service.admit_manual(branch.id, expected_revision=1, request_key="before-linking")
        else:
            branch = await task_service.create(CreateTask(title="Manual branch"))
    if automated:
        (run,) = await _runs(branch)
        assert await _dispatch(run) == "done" and calls == ["INBOX"]
    with workspace.scope():
        branch = await _link(await task_service.get(branch.id), (gate, success))
        await task_service.complete(branch.id, branch.version)
        join = await _link(await _publish(plan, "Join"), (await task_service.get(branch.id), success))
        await _confirm(join)
    await _tick(workspace)
    assert not await _runs(join)
    with workspace.scope():
        await task_service.complete(gate.id, gate.version)
    await _tick(workspace)
    if automated:
        assert not await _runs(join)
        assert len(await _runs(branch)) == 1
    else:
        (admitted,) = await _runs(join)
        assert admitted.status == "pending"


async def _approval(workspace):
    task = await task_service.create(CreateTask(title="Additional approval"))
    reference = await task_decision_service.propose(
        task.id,
        expected_version=task.version,
        reviewer_id=workspace.user.id,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        reason="Review",
    )
    return task, reference


@pytest.mark.parametrize("close_branch", [False, True])
async def test_finished_activation_cannot_cover_a_new_approval(workspace, monkeypatch, close_branch):
    plan, calls = await _mail(workspace, monkeypatch)
    with workspace.scope():
        before = await task_service.create(CreateTask(title="Before"))
        branch = await _link(await _publish(plan), (before, {"requires": "success"}))
        await task_service.complete(before.id, before.version)
        await _confirm(branch)
    await _tick(workspace)
    (run,) = await _runs(branch)
    assert await _dispatch(run) == "done" and calls == ["INBOX"]
    with workspace.scope():
        join = await _link(await _publish(plan), (await task_service.get(branch.id), {"requires": "success"}))
        preview = await activation_service.preview(join.id, "activate")
        assert preview["reason"] == "ready"
        approval, reference = await _approval(workspace)
        branch = await _link(
            await task_service.get(branch.id),
            (approval, {"requires": "accepted", "decision_id": int(reference.split(":")[1])}),
        )
        if close_branch:
            branch = (await task_service.complete(branch.id, branch.version)).task
        with pytest.raises(PlannerConflict, match="prerequisite_unavailable"):
            await activation_service.preview(join.id, "activate")
        with pytest.raises(PlannerConflict, match="prerequisite_unavailable"):
            await activation_service.confirm(join.id, "activate", preview["confirmation"])
    await _tick(workspace)
    assert not await _runs(join)


async def test_join_excludes_waiting_scheduled_branch_before_cron(workspace):
    plan = mail_plan(*await _connection(workspace))
    scheduled = {**plan, "trigger": {"type": "schedule", "cron": "1 1 1 1 *", "timezone": "UTC"}}
    with workspace.scope():
        approval, reference = await _approval(workspace)
        excluded = await _link(
            await _publish(scheduled),
            (approval, {"requires": "rejected", "decision_id": int(reference.split(":")[1])}),
        )
        complete = await task_service.create(CreateTask(title="Independent"))
        join = await _link(
            await _publish(plan), (excluded, {"requires": "success"}), (complete, {"requires": "success"})
        )
        await _confirm(excluded)
        await _confirm(join)
        await task_service.complete(complete.id, complete.version)
        preview = await task_decision_service.preview(approval.id, reference, outcome="accepted")
        await task_decision_service.decide(approval.id, confirmation=preview["confirmation"], reason="Reviewed")
    await _tick(workspace)
    (run,) = await _runs(join, excluded)
    assert run.task_id == join.id
    with workspace.scope():
        assert await _reason(excluded) == "branch_not_taken"


async def test_completing_successful_linked_branch_preserves_join_once(workspace, monkeypatch):
    plan, calls = await _mail(workspace, monkeypatch)
    success = {"requires": "success"}
    with workspace.scope():
        root = await task_service.create(CreateTask(title="Start"))
        branch = await _link(await _publish({**plan, "steps": plan["steps"][:2]}, "Branch"), (root, success))
        join = await _link(await _publish(plan, "Join"), (branch, success))
        await _confirm(branch)
        await _confirm(join)
        await task_service.complete(root.id, root.version)
    await _tick(workspace)
    (first,) = await _runs(branch, join)
    assert first.task_id == branch.id and await _dispatch(first) == "done"
    with workspace.scope():
        current = await task_service.get(branch.id)
        async with async_session_maker() as db:
            await task_service.complete(branch.id, current.version, session=db)
            await db.rollback()
            restored = await db.get(Task, branch.id)
            assert restored.version == current.version == (await activation_for(db, restored)).task_version
        await task_service.complete(branch.id, current.version)
        await task_service.complete(branch.id, current.version)
    await asyncio.gather(_tick(workspace), _tick(workspace))
    (second,) = await _runs(join)
    assert await _dispatch(second) == "done"
    await _tick(workspace)
    assert [(run.id, run.status) for run in await _runs(branch, join)] == [(first.id, "done"), (second.id, "done")]
    assert calls == ["INBOX", "INBOX"]
