"""Task-owned PostgreSQL: pause, exhaustion, retained history and visibility."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import Job
from app.models.planner import Task, TaskRun, TaskTrigger
from app.services.planner.canonical_tasks import task_service
from app.services.planner.contracts import TaskReschedule
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from app.services.task_run_triggers import task_trigger_service
from app.services.task_run_worker import project_job_status
from app.types import ActionType
from tests.jobs.test_p22_t04_run_admission_db import _publish
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _scheduled(workspace):
    require_isolated_schema()
    task, ref, _ = await _publish(workspace, scheduled=True)
    with workspace.scope():
        trigger = await task_trigger_service.configure(
            task.id, revision=ref.revision, expected_version=ref.task_version, enabled=True
        )
    return task, ref, trigger


async def _settle(workspace, receipt, status="done"):
    async with async_session_maker() as session, session.begin():
        job = await session.get(Job, receipt.job_id, with_for_update=True)
        job.status = status
        await project_job_status(session, workspace.tenants[0].id, receipt.run_id, receipt.job_id, status)


async def test_pause_even_when_schedule_checkbox_false_and_atomic_resume(workspace):
    task, ref, trigger = await _scheduled(workspace)
    with workspace.scope():
        current = await task_service.get(task.id)
        paused = await task_service.pause(task.id, current.version, "Waiting", pause_schedule=False)
        assert paused.status == "todo" and paused.paused_at is not None
        async with async_session_maker() as session:
            row = await session.get(TaskTrigger, trigger.trigger_id)
            assert row.enabled is False and row.next_due_at is None
        resumed = await task_service.resume(task.id, paused.version)
        assert resumed.status == "in_progress" and resumed.paused_at is None
        async with async_session_maker() as session:
            row = await session.get(TaskTrigger, trigger.trigger_id)
            assert row.enabled and row.next_due_at is not None


async def test_admission_rechecks_pause_if_trigger_was_stale_or_reenabled(workspace):
    task, ref, trigger = await _scheduled(workspace)
    async with async_session_maker() as session, session.begin():
        row = await session.get(Task, task.id)
        row.paused_at = datetime.now(timezone.utc)
    with tenant_scope(workspace.tenants[0].id):
        async with async_session_maker() as session, session.begin():
            row = await session.get(TaskTrigger, trigger.trigger_id)
            with pytest.raises(TaskRunAdmissionError, match="occurrence_unavailable"):
                await task_run_service.admit_scheduled(
                    row, occurrence_at=trigger.next_due_at, now=trigger.next_due_at, session=session
                )
        await task_trigger_service.tick(workspace.tenants[0].id, trigger.next_due_at)
    async with async_session_maker() as session:
        assert await session.scalar(select(TaskRun.id).where(TaskRun.task_id == task.id)) is None
        assert not (await session.get(TaskTrigger, trigger.trigger_id)).enabled


@pytest.mark.parametrize("outcome", ["done", "failed"])
async def test_last_due_run_settles_before_automatic_completion(workspace, outcome):
    task, ref, trigger = await _scheduled(workspace)
    async with async_session_maker() as session, session.begin():
        row = await session.get(Task, task.id)
        row.due_at = trigger.next_due_at
    with tenant_scope(workspace.tenants[0].id):
        assert (await task_trigger_service.tick(workspace.tenants[0].id, trigger.next_due_at))["enqueued"] == 1
    with workspace.scope():
        receipt = (await task_run_service.list_receipts(task.id))["items"][0]
    with tenant_scope(workspace.tenants[0].id):
        await task_trigger_service.tick(workspace.tenants[0].id, trigger.next_due_at + timedelta(seconds=1))
    with workspace.scope():
        assert (await task_service.get(task.id)).status != "done"
    await _settle(workspace, receipt, outcome)
    with tenant_scope(workspace.tenants[0].id):
        await task_trigger_service.tick(workspace.tenants[0].id, trigger.next_due_at + timedelta(seconds=2))
    with workspace.scope():
        completed = await task_service.get(task.id)
        assert completed.status == "done" and completed.completed_at is not None
        assert (await task_run_service.get_receipt(receipt.run_id)).status == outcome


async def test_deadline_extension_before_settlement_prevents_premature_completion(workspace):
    task, ref, trigger = await _scheduled(workspace)
    async with async_session_maker() as session, session.begin():
        (await session.get(Task, task.id)).due_at = trigger.next_due_at
    with tenant_scope(workspace.tenants[0].id):
        await task_trigger_service.tick(workspace.tenants[0].id, trigger.next_due_at)
    with workspace.scope():
        receipt = (await task_run_service.list_receipts(task.id))["items"][0]
        current = await task_service.get(task.id)
        await task_service.reschedule(
            task.id,
            TaskReschedule(
                expected_version=current.version,
                scope="occurrence",
                due_at=trigger.next_due_at + timedelta(days=1),
                timezone="UTC",
            ),
        )
    await _settle(workspace, receipt)
    with tenant_scope(workspace.tenants[0].id):
        await task_trigger_service.tick(workspace.tenants[0].id, trigger.next_due_at + timedelta(seconds=2))
    with workspace.scope():
        assert (await task_service.get(task.id)).status == "in_progress"


async def test_retention_compacts_details_but_keeps_idempotency_and_jobs(workspace, monkeypatch):
    monkeypatch.setattr(settings, "TASK_RUN_HISTORY_LIMIT", 2)
    task, ref, _ = await _publish(workspace)
    receipts = []
    with workspace.scope():
        for number in range(4):
            receipt = await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key=f"manual-{number}"
            )
            receipts.append(receipt)
            await _settle(workspace, receipt)
        rows = (await task_run_service.list_receipts(task.id))["items"]
        assert [row.run_id for row in rows] == [receipts[3].run_id, receipts[2].run_id]
        replay = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="manual-0")
        assert replay.replayed and replay.run_id == receipts[0].run_id
        assert (await task_run_service.results(receipts[0].run_id))["expired"] is True
    async with async_session_maker() as session:
        old = await session.get(TaskRun, receipts[0].run_id)
        assert old.admitted_inputs_encrypted == "" and old.result == {"history_expired": True}
        assert await session.get(Job, receipts[0].job_id) is not None


async def test_completed_day_filter_uses_workspace_timezone_and_explicit_done_keeps_history(workspace):
    from app.models import Tenant
    from app.services.workspace.task_hub import _apply_task_filters
    from app.services.workspace.task_queries import default_task_visibility

    task, _, _ = await _publish(workspace)
    async with async_session_maker() as session, session.begin():
        tenant = await session.get(Tenant, workspace.tenants[0].id)
        tenant.timezone = "Europe/Kirov"
        row = await session.get(Task, task.id)
        row.status = "done"
        row.completed_at = datetime(2026, 12, 6, 21, 10, tzinfo=timezone.utc)
    async with async_session_maker() as session:
        # The same UTC day spans two local dates. It must be hidden after local midnight.
        visible = select(Task.id).where(
            Task.id == task.id, default_task_visibility(now=datetime(2026, 12, 6, 23, tzinfo=timezone.utc))
        )
        assert await session.scalar(visible) == task.id
        hidden = select(Task.id).where(
            Task.id == task.id, default_task_visibility(now=datetime(2026, 12, 7, 20, tzinfo=timezone.utc))
        )
        assert await session.scalar(hidden) is None
    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            identity = await task_service.action_actor(session, ActionType.VIEW)
            query = _apply_task_filters(select(Task.id), identity, status="done").where(Task.id == task.id)
            assert await session.scalar(query) == task.id
        completed = await task_service.get(task.id)
        changed = await task_service.reschedule(
            task.id,
            TaskReschedule(
                expected_version=completed.version,
                scope="occurrence",
                due_at=datetime.now(timezone.utc) + timedelta(days=2),
                timezone="UTC",
            ),
        )
        assert changed.status == "done" and changed.version > completed.version
