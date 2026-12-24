"""Real claim, payer and failure persistence with synthetic handlers and notifications."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.permissions import get_current_user, has_permission, service_permission_scope
from app.core.personal_catalog_context import current_catalog_owner_id
from app.core.tenant_context import tenant_scope
from app.jobs import dispatcher
from app.models import AgentTask, Job
from app.services.billing.payer import consent_current_user_as_task_payer
from tests.shared.fixtures.scheduled_payer import scheduled_payer
from tests.shared.legacy_enqueue import enqueue_legacy_job
from tests.shared.legacy_task_creation import create_legacy_schedule

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = pytest.mark.tenancy


@pytest.fixture(autouse=True)
async def _billing_and_notifications(workspace, monkeypatch):
    monkeypatch.setattr(dispatcher, "_notify_job_result", AsyncMock())
    async with scheduled_payer(workspace, monkeypatch):
        yield


async def claimed_job(workspace, job_type="learn", *, consent=True):
    tenant = workspace.tenants[0]
    with tenant_scope(tenant.id):
        with service_permission_scope("agenttask", "create"):
            task = await create_legacy_schedule(
                name=f"returned-failure-{uuid4().hex}",
                cron_expr="0 0 * * *",
                job_type=job_type,
                payload={},
                is_active=False,
            )
        assert not has_permission(get_current_user(), "agenttask", "create")
        if consent:
            with workspace.scope():
                payer = await consent_current_user_as_task_payer(task.id)
                assert payer.payer_user_id == workspace.user.id
        assert get_current_user() is None
        pending = await enqueue_legacy_job(job_type, agent_task_id=task.id, max_attempts=3)
        job = await Job.objects.claim_job(pending.id)
        assert job is not None and job.attempts == 1 and job.initiated_by_user_id is None
    return task, job


def failed_handler(workspace, result):
    """Assert arrange authority does not reach dispatcher effects."""

    async def fail(payload):
        assert get_current_user() is None
        assert not has_permission(None, "agenttask", "create")
        assert current_catalog_owner_id() == workspace.user.id
        return result

    return AsyncMock(side_effect=fail)


async def test_declared_failure_persists_job_and_task_failure_with_known_cost(workspace):
    task, job = await claimed_job(workspace)
    handler = failed_handler(workspace, {"status": "failed", "error": "invalid_structured_output", "llm_cost": 0.031})
    await dispatcher.execute_job(job, handler, allow_retry=True)
    with tenant_scope(workspace.tenants[0].id):
        stored = await Job.objects.get(id=job.id)
        task = await AgentTask.objects.get(id=task.id)
        assert stored.status == "failed" and stored.finished_at is not None
        assert stored.error == "invalid_structured_output" and float(stored.llm_cost) == pytest.approx(0.031)
        assert stored.result == {"status": "failed", "error": "invalid_structured_output", "llm_cost": 0.031}
        assert task.last_status == "failed" and task.last_error == "invalid_structured_output"
    handler.assert_awaited_once()
    assert dispatcher._notify_job_result.await_args.kwargs["success"] is False


async def test_unknown_provider_error_is_not_persisted_as_raw_text(workspace):
    _, job = await claimed_job(workspace, "reflect")
    handler = failed_handler(workspace, {"status": "failed", "error": "PRIVATE-PROVIDER-TEXT", "llm_cost": None})
    await dispatcher.execute_job(job, handler)
    with tenant_scope(workspace.tenants[0].id):
        stored = await Job.objects.get(id=job.id)
        assert stored.status == "failed" and stored.error == "handler_returned_failure"
        assert stored.result["llm_cost"] is None
        assert "PRIVATE" not in str(stored.result) + stored.error
    handler.assert_awaited_once()
    dispatcher._notify_job_result.assert_awaited_once()
    assert "PRIVATE" not in str(dispatcher._notify_job_result.await_args)


async def test_inline_path_returns_failed_instead_of_done(workspace, monkeypatch):
    _, job = await claimed_job(workspace)
    handler = failed_handler(workspace, {"status": "failed", "error": "llm_call_failed", "llm_cost": None})
    monkeypatch.setitem(dispatcher.HANDLERS, "learn", handler)
    result = await dispatcher._run_claimed_inline(job)
    assert result["status"] == "failed" and result["error"] == "llm_call_failed"
    assert result["job_id"] == job.id
    handler.assert_awaited_once()


@pytest.mark.parametrize("kind", ["learn", "reflect"])
async def test_missing_consent_skips_handler_even_with_a_workspace_owner(workspace, kind):
    _, job = await claimed_job(workspace, kind, consent=False)
    handler = AsyncMock(side_effect=AssertionError("missing payer must stop before handler"))
    await dispatcher.execute_job(job, handler)
    handler.assert_not_awaited()
    dispatcher._notify_job_result.assert_not_awaited()
    with tenant_scope(workspace.tenants[0].id):
        stored = await Job.objects.get(id=job.id)
        assert stored.status == "done"
        assert stored.result == {"status": "skipped", "reason": "task_payer_unavailable"}
        assert stored.llm_cost is None
