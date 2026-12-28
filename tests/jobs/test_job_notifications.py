"""Claimed job outcomes, canonical run projection and personal notifications."""

from datetime import datetime, timezone

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import JobClaim, OutcomeAck
from app.jobs.dispatcher import _notify_job_result, execute_job
from app.models import Job, Notification, NotificationReceipt
from app.models.planner import TaskPlanRevision, TaskRun
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.types import NotificationType
from tests.shared.fixtures.personal_workspace import personal_world

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
def workspace(personal_world):
    with tenant_scope(personal_world.tenants[0].id):
        yield personal_world


async def _collect_job(world, *, addressed=True):
    pending = await Job.objects.create(
        job_type="collect",
        # An untrusted payload must neither address an automatic report nor redirect a manual one.
        payload={"initiated_by_user_id": world.users[1].id},
        initiated_by_user_id=world.users[0].id if addressed else None,
        run_at=datetime.now(timezone.utc),
        max_attempts=1,
    )
    claimed = await Job.objects.claim_job(pending.id)
    assert claimed is not None and claimed.status == "running"
    return claimed


@pytest.fixture
async def task_job(workspace, monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    tenant, owner = workspace.tenants[0].id, workspace.users[0]
    with permission_scope(owner, member_grants=workspace_grants("owner")):
        task = await task_service.create(CreateTask(title="Private run", visibility="private"))
    now = datetime.now(timezone.utc)
    async with async_session_maker() as session, session.begin():
        session.add(TaskPlanRevision(tenant_id=tenant, task_id=task.id, revision=1, definition_encrypted="{}"))
        await session.flush()
        run = TaskRun(
            tenant_id=tenant,
            task_id=task.id,
            revision=1,
            manual_actor_id=owner.id,
            principal_id=owner.id,
            request_key=workspace.tag,
            fingerprint=workspace.tag,
            effective_at=now,
            status="pending",
            admitted_inputs_encrypted="{}",
        )
        session.add(run)
        await session.flush()
        job = Job(
            tenant_id=tenant,
            task_run_id=run.id,
            initiated_by_user_id=owner.id,
            run_at=now,
            job_type="task.execute",
            max_attempts=1,
        )
        session.add(job)
        await session.flush()
        run.job_id = job.id
    claimed = await Job.objects.claim_job(job.id)
    assert claimed is not None and claimed.status == "running"
    return claimed


async def _only_notice(world, kind):
    async with async_session_maker() as session:
        events = await session.scalars(select(Notification).where(Notification.tenant_id == world.tenants[0].id))
        event = events.one()
        assert event.notification_type == kind
        recipients = await session.scalars(
            select(NotificationReceipt.user_id).where(NotificationReceipt.notification_id == event.id)
        )
        assert recipients.all() == [world.users[0].id]
        return event


async def test_claimed_failure_sets_status_and_error(task_job):
    receipt = await Job.objects.mark_failed(task_job.id, "boom", claim=JobClaim.capture(task_job))
    assert receipt.acknowledgement == OutcomeAck.FAILED
    async with async_session_maker() as session:
        job = await session.get(Job, task_job.id)
        assert job.status == "failed" and job.error == "boom"
        assert job.started_at is not None and job.finished_at is not None
        run = await session.get(TaskRun, job.task_run_id)
        assert run.status == "failed" and run.result["code"] == "task_execution_failed"


async def test_notify_failure_creates_api_error(workspace):
    job = await _collect_job(workspace)
    await _notify_job_result(job, success=False, error="auth failed")
    note = await _only_notice(workspace, NotificationType.API_ERROR)
    assert "не выполнена" in note.message and "auth failed" not in note.message


async def test_notify_success_creates_report_ready(workspace):
    job = await _collect_job(workspace)
    await _notify_job_result(job, success=True, result={"sources": 2, "items": 5})
    note = await _only_notice(workspace, NotificationType.REPORT_READY)
    assert "успешно завершена" in note.message


async def test_execute_job_failure_notifies_without_raw_error(workspace):
    async def boom(_payload):
        raise RuntimeError("kaboom")

    job = await _collect_job(workspace)
    await execute_job(job, boom)
    job = await Job.objects.get(id=job.id)
    assert job.status == "failed"
    assert job.error.endswith("runtime_error")
    assert "kaboom" not in job.error
    note = await _only_notice(workspace, NotificationType.API_ERROR)
    assert "kaboom" not in note.message


@pytest.mark.parametrize("failed", [False, True])
async def test_execute_job_updates_task_run_and_notifies(workspace, task_job, failed):
    async def handler(_payload):
        return {"status": "failed"} if failed else {"status": "done"}

    await execute_job(task_job, handler)
    async with async_session_maker() as session:
        job = await session.get(Job, task_job.id)
        run = await session.get(TaskRun, job.task_run_id)
        assert run.status == job.status == ("failed" if failed else "done")
        assert job.error == ("handler_returned_failure" if failed else None)
        if failed:
            assert run.result["code"] == "task_execution_failed"
        else:
            assert not (run.result or {}).get("code")
    note = await _only_notice(workspace, NotificationType.API_ERROR if failed else NotificationType.REPORT_READY)
    assert note.related_entity_type == "canonical_task" and note.related_entity_id == run.task_id
    assert note.dedup_key == f"task-run:{run.id}:outcome"


@pytest.mark.parametrize("addressed, skipped", [(True, False), (False, False), (True, True)])
async def test_execute_collect_reports_only_addressed_non_skipped_success(workspace, addressed, skipped):
    result = {"status": "skipped", "reason": "cost_cap", "llm_cost": 0.0} if skipped else {"sources": 1, "collected": 1}

    async def handler(_payload):
        return result

    job = await _collect_job(workspace, addressed=addressed)
    with permission_scope(workspace.users[1]):
        await execute_job(job, handler)
    job = await Job.objects.get(id=job.id)
    assert job.status == "done" and job.result == result and job.error is None
    if addressed and not skipped:
        await _only_notice(workspace, NotificationType.REPORT_READY)
    else:
        async with async_session_maker() as session:
            assert (
                await session.scalar(select(Notification.id).where(Notification.tenant_id == workspace.tenants[0].id))
                is None
            )
