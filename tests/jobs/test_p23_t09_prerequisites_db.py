"""Real dependency edits, confirmed one-shot admissions and queue recovery on PostgreSQL."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models.planner import TaskRun, TaskTrigger
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.dependencies import DependencyChange, DependencyEdit, dependency_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from app.services.task_run_triggers import task_trigger_service
from tests.jobs.test_p22_t03_execution_plan_db import _connection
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
