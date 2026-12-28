"""Digest admission, dispatch and replay on the contracted schema."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.jobs.handlers import handle_digest
from app.jobs.progress import current_claim
from app.models import DigestRun, DigestSubscription, DigestSubscriptionBatch, Job
from app.models.managers.job_manager import JobManager
from app.models.managers.personal_billing_manager import PersonalBillingError
from app.models.notifications.digest_subscription import DigestDeliveryReceipt
from app.services.billing.payer import consent_current_user_as_task_payer
from app.services.digest import canonical_delivery
from app.tasks.schedule_storage import ScheduleRetired
from tests.shared.fixtures.digest_delivery import admit
from tests.shared.fixtures.digest_delivery import digest_delivery as digest_delivery
from tests.shared.fixtures.digest_delivery import dispatch, request

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_dispatcher_passes_only_the_admitted_digest_identity(workspace, digest_delivery):
    d = digest_delivery
    claims = []

    async def send(*args, **kwargs):
        claims.append(current_claim())
        return {"outcome": "sent", "message_id": "1234"}

    d.send.side_effect = send
    with workspace.scope():
        with pytest.raises(PersonalBillingError, match="retired_schedule_reference"):
            await consent_current_user_as_task_payer(d.task)
        with pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
            await JobManager().enqueue("digest", {"period": "week"}, agent_task_id=d.task)
        with pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
            await handle_digest({"agent_task_id": d.task, "period": "week"})
        d.send.assert_not_awaited()
        assert (await admit(d))["enqueued"]
        assert (await dispatch(d))["status"] == "done"
        (claim,) = claims
        assert claim.agent_task_id is None and claim.job_type == canonical_delivery.JOB_TYPE
        assert claim.tenant_id == d.tenant and claim.initiated_by_user_id == workspace.user.id
        async with async_session_maker() as db:
            receipt = await db.get(DigestDeliveryReceipt, claim.job_id)
            assert (receipt.subscription_id, receipt.task_id, receipt.state) == (d.sid, d.task, "sent")


async def test_schedule_to_channel_end_to_end(workspace, digest_delivery):
    d = digest_delivery
    with workspace.scope():
        assert (await canonical_delivery.tick(d.due - timedelta(seconds=1)))["enqueued"] == 0
        assert (await canonical_delivery.tick(d.due))["enqueued"] == 1
        async with async_session_maker() as db:
            sub = await db.get(DigestSubscription, d.sid)
            job = await db.get(Job, sub.native_last_job_id)
            assert job.status == "pending" and job.agent_task_id is None
            assert sub.protected_handoff["phase"] == "pending" and sub.native_due_at == d.due
        assert (await dispatch(d))["status"] == "done"
        d.send.assert_awaited_once()
        assert d.send.await_args.args[0] == "f7-synthetic" and "Synthetic preview" in d.send.await_args.args[1]
        async with async_session_maker() as db:
            sub = await db.get(DigestSubscription, d.sid)
            assert sub.native_due_at == d.due + timedelta(days=1) and sub.protected_handoff["phase"] == "sent"
            assert (await db.get(Job, job.id)).status == "done"
            batch = (await db.scalars(select(DigestSubscriptionBatch).filter_by(subscription_id=d.sid))).one()
            run = await db.get(DigestRun, batch.run_id)
            assert batch.status == run.status == "sent" and run.agent_task_id is None
            part = run.delivery_state["targets"][0]["parts"][0]
            assert part["status"] == "sent" and part["message_id"] == "synthetic"
        assert (await canonical_delivery.tick(d.due))["enqueued"] == 0
        assert await JobManager.claim_job(job.id) is None
        d.send.assert_awaited_once()


async def test_handler_rejects_unknown_period(workspace, digest_delivery):
    with workspace.scope():
        result = await handle_digest({"period": "hour"})
        assert result["status"] == "failed" and "hour" in result["error"]
        digest_delivery.send.assert_not_awaited()


@pytest.mark.parametrize("outcome", ["rejected", "uncertain"])
async def test_failed_delivery_stops_for_review_and_retains_one_snapshot(workspace, digest_delivery, outcome):
    d = digest_delivery
    d.send.return_value = {"outcome": outcome}
    with workspace.scope():
        preview = await request(d)
        assert (await request(d, "confirm", preview["confirmation"]))["enqueued"]
        assert (await dispatch(d))["status"] == "failed"
        assert (await request(d, "confirm", preview["confirmation"]))["status"] == "hold"
        assert (await canonical_delivery.tick(d.due + timedelta(days=1)))["enqueued"] == 0
        async with async_session_maker() as db:
            job = (await db.scalars(select(Job).filter_by(tenant_id=d.tenant))).one()
            assert job.status == "failed" and job.attempts == job.max_attempts == 1
            receipt = await db.get(DigestDeliveryReceipt, job.id)
            assert receipt.state == "hold"
            batch = (await db.scalars(select(DigestSubscriptionBatch).filter_by(subscription_id=d.sid))).one()
            run = (await db.scalars(select(DigestRun).filter_by(tenant_id=d.tenant))).one()
            assert batch.run_id == run.id and batch.delivery_job_id == job.id
            assert run.delivery_state["targets"][0]["parts"][0]["status"] == outcome
        assert await JobManager.claim_job(job.id) is None
        d.send.assert_awaited_once()


async def test_confirmed_oneoff_consumes_the_scheduled_window_once(workspace, digest_delivery):
    d = digest_delivery
    with workspace.scope():
        view = await request(d)
        assert (await request(d, "confirm", view["confirmation"]))["enqueued"]
        assert (await request(d, "confirm", view["confirmation"]))["status"] == "pending"
        assert (await canonical_delivery.tick(d.due))["enqueued"] == 0
        assert (await dispatch(d))["status"] == "done"
        assert (await request(d, "confirm", view["confirmation"]))["status"] == "sent"
        assert (await canonical_delivery.tick(d.due))["enqueued"] == 0
        d.send.assert_awaited_once()
