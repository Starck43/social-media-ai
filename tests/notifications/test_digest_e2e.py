"""End-to-end M2 acceptance: cron schedule → job → digest → channel.

Uses the historical poll fixture, real queue and digest builder on a disposable database;
only the LLM summary and the outbound channel HTTP call are stubbed.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.jobs import dispatcher
from app.jobs.handlers import handle_digest
from app.jobs.recovery_policy import outcome_unconfirmed
from app.models import AgentTask, DigestRun, Job
from app.services.digest import builder
from tests.shared.legacy_enqueue import tick_tenant
from tests.shared.legacy_task_creation import create_legacy_schedule

SCHEDULE_NAME = "it-e2e-digest"
ONCE_NAME = "it-e2e-once"

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
async def _delivery_workspace(workspace, monkeypatch):
    """Only this fixture's workspace may receive notifications and audit events."""
    from types import SimpleNamespace

    from app.models import TenantChannel
    from tests.p11_t12_audit_cleanup import purge_tenant_audit_events

    tenant = workspace.tenants[0]
    account = SimpleNamespace(user_id=workspace.user.id, is_active=True, configured_at=None)
    monkeypatch.setattr("app.services.billing.payer.resolve_scheduled_task_payer", AsyncMock(return_value=account))
    monkeypatch.setattr("app.services.billing.payer.consent_current_user_as_task_payer", AsyncMock())
    try:
        with workspace.scope():
            await TenantChannel.objects.create(
                tenant_id=tenant.id, channel="telegram", chat_id="@chan", is_active=True, is_digest_target=True
            )
            yield
    finally:
        await purge_tenant_audit_events(tenant.id)


async def _dispatch(schedule):
    """Claim only the queue entry owned by this test."""
    pending = await Job.objects.filter(agent_task_id=schedule.id, job_type="digest", status="pending")
    if not pending:
        return 0
    (job,) = pending
    claimed = await dispatcher.jobs.claim_job(job.id)
    assert claimed is not None
    await dispatcher._execute_claimed(claimed)
    return 1


async def make_schedule(name=SCHEDULE_NAME, **fields):
    return await create_legacy_schedule(name=name, **fields)


async def test_dispatcher_passes_agent_task_id_to_handler(monkeypatch):
    """Job context in columns (agent_task_id) must reach the handler payload."""
    seen = {}

    async def fake_handler(payload):
        seen.update(payload)
        return {"ok": True}

    monkeypatch.setitem(dispatcher.HANDLERS, "digest", fake_handler)
    schedule = await make_schedule(
        name=SCHEDULE_NAME,
        cron_expr="0 9 * * *",
        job_type="digest",
        payload={"period": "week"},
        is_active=True,
    )
    await dispatcher.jobs.enqueue(job_type="digest", payload=schedule.payload, agent_task_id=schedule.id)

    assert await _dispatch(schedule) == 1
    assert seen["agent_task_id"] == schedule.id
    assert seen["period"] == "week"
    assert isinstance(seen["job_id"], int)


async def test_schedule_to_channel_end_to_end(monkeypatch):
    """A due schedule produces exactly one digest delivery in its channel."""
    from app.channels import registry as registry_module

    sent: list[str] = []

    class StubChannel:
        async def send(self, chat_id, text, parse_mode=None):
            sent.append(text)
            return {"success": True, "message_id": 1234}

    async def fake_summarize(data):
        return "Тестовая сводка", {"model": "test-model"}

    monkeypatch.setattr(registry_module, "get_channel", lambda name: StubChannel())
    monkeypatch.setattr(registry_module.settings, "TELEGRAM_DIGEST_CHANNEL_ID", "@chan")
    monkeypatch.setattr(registry_module.settings, "MAX_CHANNEL_ID", "")
    monkeypatch.setattr(builder, "_summarize", fake_summarize)

    due = datetime.now(timezone.utc) - timedelta(minutes=1)
    schedule = await make_schedule(
        name=SCHEDULE_NAME,
        cron_expr="0 9 * * *",
        job_type="digest",
        payload={"period": "day"},
        is_active=True,
        next_run_at=due,
    )

    # Runner pass enqueues the job and advances the schedule. Enqueueing is not
    # a run result, so the task reads "queued" until the worker reports back.
    stats = await tick_tenant(schedule.tenant_id)
    assert stats["enqueued"] == 1

    refreshed = await AgentTask.objects.get(id=schedule.id)
    assert refreshed.next_run_at > due
    assert refreshed.last_status == "queued"

    # Worker claims its job → digest built and delivered
    assert await _dispatch(schedule) == 1
    assert len(sent) == 1 and "Тестовая сводка" in sent[0]
    assert (await AgentTask.objects.get(id=schedule.id)).last_status == "ok"

    run = await DigestRun.objects.get(agent_task_id=schedule.id)
    assert run.status == "sent" and run.message_id == "1234"

    # Rows come back without an ORDER BY, so pick jobs by id, never by position.
    (job,) = await Job.objects.filter(job_type="digest")
    assert job.status == "done"

    # Re-running the same period is a no-op (idempotent), and a fresh job
    # for it does not deliver a second message.
    again = await dispatcher.jobs.enqueue(job_type="digest", payload={"period": "day"}, agent_task_id=schedule.id)
    assert again.id != job.id
    assert await _dispatch(schedule) == 1
    assert len(sent) == 1

    skipped = await Job.objects.get(id=again.id)
    assert skipped.status == "done" and skipped.result["reason"] == "already_sent"


async def test_handler_rejects_unknown_period(monkeypatch):
    result = await handle_digest({"period": "hour"})
    assert result["status"] == "failed" and "hour" in result["error"]


async def test_failed_delivery_stops_for_review_and_reattempt_reuses_run_row(monkeypatch):
    """A delivery nobody received is not retried blindly; a new attempt reuses the run row.

    The legacy path cannot tell a rejection from a lost acknowledgement, so the
    dispatcher records a terminal "outcome unconfirmed" failure instead of an
    automatic retry. A later attempt for the same (schedule, period) — an
    operator decision — must reuse the digest_runs row (unique constraint) and
    actually deliver.
    """
    from app.channels import registry as registry_module

    attempts: list[str] = []

    class FlakyChannel:
        async def send(self, chat_id, text, parse_mode=None):
            attempts.append(text)
            if len(attempts) == 1:
                return {"success": False, "error": "temporary upstream failure"}
            return {"success": True, "message_id": 999}

    async def fake_summarize(data):
        return "Сводка", {"model": "test-model"}

    monkeypatch.setattr(registry_module, "get_channel", lambda name: FlakyChannel())
    monkeypatch.setattr(registry_module.settings, "TELEGRAM_DIGEST_CHANNEL_ID", "@chan")
    monkeypatch.setattr(registry_module.settings, "MAX_CHANNEL_ID", "")
    monkeypatch.setattr(builder, "_summarize", fake_summarize)

    schedule = await make_schedule(
        name=SCHEDULE_NAME,
        cron_expr="0 9 * * *",
        job_type="digest",
        payload={"period": "day"},
        is_active=True,
    )

    await dispatcher.jobs.enqueue(job_type="digest", payload={"period": "day"}, agent_task_id=schedule.id)
    assert await _dispatch(schedule) == 1
    assert len(attempts) == 1

    (failed,) = await Job.objects.filter(job_type="digest")
    assert failed.status == "failed" and outcome_unconfirmed(failed.error)
    assert failed.attempts == 1
    assert (await AgentTask.objects.get(id=schedule.id)).last_status == "failed"

    run = await DigestRun.objects.get(agent_task_id=schedule.id)
    assert run.status == "failed"

    # No automatic retry: nothing is left to drain and nothing else went out.
    assert await _dispatch(schedule) == 0
    assert len(attempts) == 1

    # Explicit re-attempt for the same period: a new job, the same run row.
    await dispatcher.jobs.enqueue(job_type="digest", payload={"period": "day"}, agent_task_id=schedule.id)
    assert await _dispatch(schedule) == 1

    assert len(attempts) == 2  # second attempt really went out
    retried = max(await Job.objects.filter(job_type="digest"), key=lambda job: job.id)
    assert retried.id != failed.id and retried.status == "done"
    assert (await Job.objects.get(id=failed.id)).status == "failed"

    runs = await DigestRun.objects.filter(agent_task_id=schedule.id)
    assert len(runs) == 1 and runs[0].status == "sent"


async def test_once_task_is_deactivated_after_trigger():
    """A @once schedule enqueues once and is deactivated, not rescheduled."""
    due = datetime.now(timezone.utc) - timedelta(minutes=1)
    schedule = await make_schedule(
        name=ONCE_NAME,
        cron_expr="@once",
        job_type="digest",
        payload={"period": "day"},
        is_active=True,
        next_run_at=due,
    )

    stats = await tick_tenant(schedule.tenant_id)
    assert stats["enqueued"] == 1

    refreshed = await AgentTask.objects.get(id=schedule.id)
    assert refreshed.is_active is False
    assert refreshed.next_run_at is None
    assert refreshed.last_status == "queued"

    # A second tick must not enqueue again (task is inactive, no next run)
    stats2 = await tick_tenant(schedule.tenant_id)
    assert stats2["enqueued"] == 0
