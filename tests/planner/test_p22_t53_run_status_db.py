"""Real PostgreSQL: canonical status authorization, active rows and outcome inbox."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _notify_canonical_run
from app.models import Job, Notification, NotificationReceipt
from app.models.planner import TaskRun
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_run_admission import task_run_service
from app.services.task_run_worker import project_job_status
from app.services.workspace.task_hub import _active_runs, run_status
from tests.jobs.test_p22_t04_run_admission_db import _publish

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_status_uses_the_authorized_admitted_run_and_excludes_source_content(workspace):
    task, revision, _ = await _publish(workspace)
    with workspace.scope():
        run = await task_run_service.admit_manual(task.id, expected_revision=revision.revision, request_key="status")
        view = await run_status(task.id, run.run_id)
    assert view["run_id"] == run.run_id and view["status"] == "pending"
    assert view["terminal"] is False
    assert [phase["key"] for phase in view["receipt"]["phases"]] == ["execution"]
    assert view["receipt"]["phases"][0]["percent"] is None
    assert "admitted_inputs_encrypted" not in str(view) and "checkpoint" not in str(view)
    with workspace.scope(1), pytest.raises(PlannerUnavailable):
        await run_status(task.id, run.run_id)
    with (
        tenant_scope(workspace.tenants[0].id),
        permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")),
        pytest.raises((PlannerUnavailable, PermissionError)),
    ):
        await run_status(task.id, run.run_id)


async def test_status_rejects_a_run_from_another_task(workspace):
    task, revision, _ = await _publish(workspace)
    with workspace.scope():
        run = await task_run_service.admit_manual(task.id, expected_revision=revision.revision, request_key="other")
        other = await task_service.create(CreateTask(title="Another private task"))
        with pytest.raises(ValueError, match="run_unavailable"):
            await run_status(other.id, run.run_id)


async def test_active_annotation_ignores_newer_overlap_skips(workspace):
    task, revision, _ = await _publish(workspace)
    with workspace.scope():
        active = await task_run_service.admit_manual(task.id, expected_revision=revision.revision, request_key="one")
        skipped = await task_run_service.admit_manual(task.id, expected_revision=revision.revision, request_key="two")
        assert skipped.status == "skipped"
        async with async_session_maker() as session:
            rows = await _active_runs(session, [task.id])
        assert rows[task.id]["id"] == active.run_id
        assert rows[task.id]["status"] == "pending"


async def test_terminal_notification_is_deduplicated_and_contains_only_bounded_counts(workspace):
    task, revision, _ = await _publish(workspace)
    with workspace.scope():
        run = await task_run_service.admit_manual(task.id, expected_revision=revision.revision, request_key="notify")
    async with async_session_maker() as session, session.begin():
        job = await session.get(Job, run.job_id, with_for_update=True)
        job.status = "done"
        await project_job_status(session, workspace.tenants[0].id, run.run_id, run.job_id, "done")
        row = await session.get(TaskRun, run.run_id)
        row.result = {
            "steps": {"read": {"status": "done", "count": 12}},
            "artifacts": {"private": "private-provider-content"},
        }
    claim = SimpleNamespace(
        job_id=run.job_id, tenant_id=workspace.tenants[0].id, initiated_by_user_id=workspace.user.id
    )
    with workspace.scope():
        await _notify_canonical_run(claim)
        await _notify_canonical_run(claim)
        view = await run_status(task.id, run.run_id)
        async with async_session_maker() as session:
            events = list(
                await session.scalars(
                    select(Notification).where(Notification.dedup_key == f"task-run:{run.run_id}:outcome")
                )
            )
            assert len(events) == 1
            event = events[0]
            assert event.tenant_id == workspace.tenants[0].id
            assert "Шагов выполнено: 1" in event.message and "Обработано записей: 12" in event.message
            assert "private-provider-content" not in event.message and "private-provider-content" not in str(view)
            receipts = list(
                await session.scalars(
                    select(NotificationReceipt).where(NotificationReceipt.notification_id == event.id)
                )
            )
            assert [receipt.user_id for receipt in receipts] == [workspace.user.id]
        assert view["terminal"] is True and view["outcome"]["tone"] == "ok"
