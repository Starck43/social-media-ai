"""Publish a single admitted snapshot. Uncertain attempts stay on hold."""

from datetime import datetime, timezone

from sqlalchemy import select

from app.core.database import async_session_maker
from app.jobs.progress import current_claim
from app.models import Job
from app.models.managers.job_manager import JobManager
from app.services.digest import canonical_delivery as delivery
from app.services.digest import subscriptions
from app.services.digest.delivery_outcomes import DeliveryFailure
from app.services.digest.job_delivery import publish_checkpoint
from app.services.planner.tasks import PlannerUnavailable


async def _attempt(claim, step):
    receipt = delivery.Receipt
    async with async_session_maker() as db, db.begin():
        sid = await db.scalar(
            select(receipt.subscription_id).filter_by(tenant_id=claim.tenant_id, job_id=claim.job_id, expires_at=None)
        )
        delivery._require(sid)
        async with delivery._background(db, sid):
            sub, identity, slot, proof, channel = await delivery._locked(db, sid)
            delivery._require(
                sub.native_last_job_id == claim.job_id
                and identity[1] == claim.initiated_by_user_id
                and sub.protected_handoff["phase"] == ("pending" if step == "reserve" else "hold")
            )
            job = await db.scalar(
                select(Job).where(*JobManager._claim_predicates(Job, claim), Job.status == "running").with_for_update()
            )
            delivery._require(job and job.attempts == job.max_attempts == 1 and job.finished_at is None)
            record, batch, run = await delivery.frozen(db, sub, slot)
            targets = run.delivery_state["targets"]
            delivery._require(len(targets) == 1 and targets[0]["binding_id"] == channel.id)
            visible = await subscriptions._analyses(db, sub, identity, slot.due_at)
            selected = [row for row in visible if row.id in batch.analysis_ids]
            delivery._require(
                [row.id for row in selected] == batch.analysis_ids and delivery._content(slot, selected) == run.content
            )
            if step == "reserve":
                # Commit the no-retry fence before attempting any part, including after a worker crash.
                record.state = "hold"
                delivery._save(sub, proof, "hold", snapshot=sub.protected_handoff["snapshot"])
            elif step == "settle":
                batch.status = run.status = record.state = "sent"
                sub.native_due_at = slot.next_due
                sub.last_sent_at = datetime.now(timezone.utc)
                sub.last_analysis_id = max(batch.analysis_ids)
                delivery._save(sub, proof, "sent", settled=batch, consumed=delivery._instant(slot.due_at))
            return run.id, batch.generation


async def handle(_payload):
    claim = current_claim()
    if (
        not claim
        or claim.job_type != delivery.JOB_TYPE
        or claim.tenant_id != subscriptions._tenant()
        or claim.agent_task_id is not None
    ):
        raise DeliveryFailure("canonical_digest_claim_required")

    async def check(step):
        try:
            return await _attempt(claim, step)
        except (PermissionError, PlannerUnavailable, ValueError) as exc:
            raise DeliveryFailure("canonical_digest_authority_changed") from exc

    run_id, generation = await check("reserve")

    async def alive():
        if await check("verify") != (run_id, generation):
            raise DeliveryFailure("canonical_digest_snapshot_changed")

    result = await publish_checkpoint(run_id, generation, alive)
    if result["status"] != "sent":
        raise DeliveryFailure("canonical_digest_hold", result={"status": "hold"})
    await check("settle")
    return {"status": "sent"}
