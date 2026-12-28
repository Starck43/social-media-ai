"""A stale digest claim during transport must leave one held snapshot, never a resend."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.jobs import dispatcher
from app.jobs.claim_outcomes import JobClaimLostError
from app.jobs.recovery_policy import outcome_unconfirmed
from app.models import DigestRun, DigestSubscription, Job
from app.models.notifications.digest_subscription import DigestDeliveryReceipt
from app.services.digest import canonical_delivery
from tests.shared.fixtures.digest_delivery import digest_delivery as digest_delivery
from tests.shared.fixtures.digest_delivery import dispatch, request

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_lease_loss_mid_send_stops_for_review_without_resend(workspace, digest_delivery, monkeypatch):
    d = digest_delivery
    stale = datetime.now(timezone.utc) - timedelta(minutes=31)
    with workspace.scope(1):
        pending = await dispatcher.jobs.enqueue("digest")
        other = await dispatcher.jobs.enqueue("digest")
        assert await dispatcher.jobs.claim_job(other.id)
        assert await Job.objects.filter(id=other.id).update(locked_at=stale) == 1

    with workspace.scope():
        view = await request(d)
        assert (await request(d, "confirm", view["confirmation"]))["enqueued"]
        async with async_session_maker() as db:
            job_id = (await db.get(DigestSubscription, d.sid)).native_last_job_id

        reaped = asyncio.Event()

        async def stalled_transport(*args, **kwargs):
            assert await Job.objects.filter(id=job_id, status="running").update(locked_at=stale) == 1
            # Single-attempt jobs are budget-stopped, not counted as below-budget quarantines.
            assert await dispatcher.jobs.reap_stale() == 0
            reaped.set()
            await asyncio.Event().wait()

        renew = dispatcher.jobs.renew_claim
        renewals = []

        async def gated_renew(claim, now=None):
            renewals.append(claim.job_id)
            if len(renewals) > 1:
                await reaped.wait()
            return await renew(claim, now)

        d.send.side_effect = stalled_transport
        monkeypatch.setattr(dispatcher, "_ORDINARY_HEARTBEAT_SECONDS", 0.01)
        monkeypatch.setattr(dispatcher.jobs, "renew_claim", gated_renew)
        with pytest.raises(JobClaimLostError):
            await asyncio.wait_for(dispatch(d), timeout=15)
        assert reaped.is_set() and renewals[:2] == [job_id, job_id]
        lost = await Job.objects.get(id=job_id)
        assert lost.status == "failed" and outcome_unconfirmed(lost.error)
        assert await dispatcher.jobs.claim_job(job_id) is None
        assert (await request(d, "confirm", view["confirmation"]))["status"] == "hold"
        assert (await canonical_delivery.tick(d.due + timedelta(days=2)))["enqueued"] == 0
        async with async_session_maker() as db:
            receipt = await db.get(DigestDeliveryReceipt, job_id)
            assert receipt.state == "hold" and receipt.due_at == d.due
            sub = await db.get(DigestSubscription, d.sid)
            assert sub.native_last_job_id == job_id and sub.native_due_at == d.due
            run = (await db.scalars(select(DigestRun).filter_by(tenant_id=d.tenant))).one()
            part = run.delivery_state["targets"][0]["parts"][0]
            assert part["status"] == "in_flight" and part["message_id"] is None
            assert not await db.scalar(select(Job.id).filter_by(tenant_id=d.tenant, status="pending"))
        d.send.assert_awaited_once()
    with workspace.scope(1):
        assert (await Job.objects.get(id=pending.id)).status == "pending"
        running = await Job.objects.get(id=other.id)
        assert running.status == "running" and running.locked_at == stale
