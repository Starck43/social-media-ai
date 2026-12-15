"""Isolated, alias-free subscription admission and reservation. No dispatcher, model or transport.

Only the private PostgreSQL test installs the cursor columns and admission ledger.
These records are NOT production scheduler-audit authority. Never register this
path in the worker or attach it to a live subscription.
"""

from datetime import datetime, timezone

from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.jobs.claim_outcomes import JobClaim
from app.models import DigestRun, DigestSubscription, DigestSubscriptionBatch, Job, Tenant, TenantChannel
from app.models.managers.job_manager import JobManager
from app.services.digest import subscriptions
from app.services.digest.checkpoint_store import _destination
from app.services.digest.checkpoints import load_checkpoint, reconstruct_html_parts
from app.services.digest.delivery_outcomes import summarize_delivery
from app.services.digest.html_parts import SPLITTER_VERSION
from app.services.digest.snapshot_factory import create_snapshot_in_session
from app.services.digest.subscription_occurrence import DigestOccurrence
from app.tasks.cron import resolve_tz
from scripts.rehearse_task_fence import _check_target


def _require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


async def _lock_workspace(db):
    await _check_target(db)
    tenant = subscriptions._tenant()
    await JobManager.lock_source_admission(db, tenant)
    workspace = await db.get(Tenant, tenant)
    _require(workspace.is_active, "workspace_inactive")
    return tenant, resolve_tz(workspace)


async def _subscription(db, tenant, zone, sid):
    _require(type(sid) is int and sid > 0, "invalid_subscription")
    sub = await db.scalar(
        select(DigestSubscription)
        .filter_by(tenant_id=tenant, id=sid, is_active=True, schedule_id=None)
        .with_for_update()
    )
    _require(sub is not None, "native_subscription_required")
    cursor = (
        await db.execute(
            text(
                "SELECT drill_due, drill_zone, drill_job FROM t12_drill.digest_subscriptions "
                "WHERE tenant_id=:tenant AND id=:sid"
            ),
            {"tenant": tenant, "sid": sid},
        )
    ).one()
    _require(cursor.drill_zone == zone, "timezone_changed")
    return sub, cursor


async def _admission(db, tenant, job_id):
    row = (
        await db.execute(
            text("SELECT * FROM t12_drill.digest_occurrence_drill WHERE tenant_id=:tenant AND job_id=:job FOR UPDATE"),
            {"tenant": tenant, "job": job_id},
        )
    ).one_or_none()
    _require(row is not None, "missing_occurrence")
    return row


def _pinned(sub, cursor, row):
    occurrence = DigestOccurrence(row.period, row.zone, row.due)
    _require(
        (sub.id, sub.task_id, sub.creator_id, sub.period, cursor.drill_zone, cursor.drill_job, cursor.drill_due)
        == (row.sid, row.task_id, row.creator_id, row.period, row.zone, row.job_id, occurrence.next_due),
        "occurrence_changed",
    )
    return occurrence


async def _receipt(db, sub, batch_id, occurrence):
    batch = await db.scalar(
        select(DigestSubscriptionBatch)
        .filter_by(tenant_id=sub.tenant_id, subscription_id=sub.id, id=batch_id)
        .with_for_update()
    )
    _require(batch is not None and (batch.period_start, batch.period_end) == occurrence.window, "batch_mismatch")
    if batch.status == "skipped":
        _require(batch.analysis_ids == [] and batch.run_id is None and batch.generation is None, "bad_skip")
        return batch
    run = await db.scalar(select(DigestRun).filter_by(tenant_id=sub.tenant_id, id=batch.run_id).with_for_update())
    _require(
        run is not None
        and run.agent_task_id is None
        and run.period == sub.period
        and (run.period_start, run.period_end) == occurrence.window
        and batch.analysis_ids
        and run.status == batch.status
        and batch.status in ("sent", "pending"),
        "unresolved_batch",
    )
    state = load_checkpoint(
        run.delivery_state,
        tenant_id=sub.tenant_id,
        run_id=run.id,
        generation=batch.generation,
        content=run.content,
        splitter=SPLITTER_VERSION,
    )
    reconstruct_html_parts(state, run.content)
    summary = summarize_delivery(state)
    if batch.status == "sent":
        _require(summary["status"] == "sent", "unconfirmed_delivery")
    else:
        # This slice has no part-resume authority. Even one unacknowledged
        # in-flight intent or a partially settled run is a stop, not a replay.
        _require(summary["pending_parts"] == summary["total_parts"], "requires_review")
        for target in state["targets"]:
            binding = await db.scalar(
                select(TenantChannel)
                .filter_by(tenant_id=sub.tenant_id, id=target["binding_id"], is_active=True, is_digest_target=True)
                .with_for_update(read=True)
            )
            _require(
                binding is not None
                and binding.channel == target["channel"]
                and _destination(binding.chat_id) == target["destination_id"],
                "recipient_changed",
            )
    return batch


async def admit(sid, observed_due, *, now=None):
    """One short transaction: recheck the due, pin a job and advance exactly one prescription."""
    async with async_session_maker() as db, db.begin():
        tenant, zone = await _lock_workspace(db)
        sub, cursor = await _subscription(db, tenant, zone, sid)
        occurrence = DigestOccurrence(sub.period, zone, cursor.drill_due)
        now = now or datetime.now(timezone.utc)
        if occurrence.due_at != observed_due or occurrence.due_at > now:
            return None
        async with subscriptions._principal(db, sub):
            pass
        if cursor.drill_job is None:
            # The initial fixture is deliberately fresh: importing pre-existing
            # history requires a separate verified transfer, not a guessed key.
            history = await db.scalar(
                select(DigestSubscriptionBatch.id).filter_by(tenant_id=tenant, subscription_id=sid).limit(1)
            )
            _require(history is None, "unbound_history")
        else:
            previous = await _admission(db, tenant, cursor.drill_job)
            prior = _pinned(sub, cursor, previous)
            job = await db.scalar(
                select(Job)
                .filter_by(
                    tenant_id=tenant,
                    id=previous.job_id,
                    status="done",
                    job_type=subscriptions.JOB_TYPE,
                    agent_task_id=None,
                    task_run_id=None,
                    initiated_by_user_id=None,
                )
                .with_for_update()
            )
            _require(job is not None and isinstance(job.result, dict), "drain_required")
            batch = await _receipt(db, sub, previous.batch_id, prior)
            _require(
                batch.status in ("skipped", "sent")
                and type(job.result.get("batch_id")) is int
                and job.result == {"batch_id": batch.id, "status": batch.status},
                "unconfirmed_predecessor",
            )
        unresolved = await db.scalar(
            select(DigestSubscriptionBatch.id)
            .filter_by(tenant_id=tenant, subscription_id=sid)
            .where(DigestSubscriptionBatch.status.not_in(("sent", "skipped")))
            .limit(1)
        )
        _require(not sub.last_error and unresolved is None, "unresolved_history")
        job = await JobManager().enqueue(subscriptions.JOB_TYPE, run_at=now, session=db)
        await db.execute(
            text(
                "INSERT INTO t12_drill.digest_occurrence_drill (tenant_id,sid,job_id,task_id,creator_id,period,zone,due) "
                "VALUES (:tenant,:sid,:job,:task,:creator,:period,:zone,:due)"
            ),
            dict(
                tenant=tenant,
                sid=sid,
                job=job.id,
                task=sub.task_id,
                creator=sub.creator_id,
                period=sub.period,
                zone=zone,
                due=occurrence.due_at,
            ),
        )
        await db.execute(
            text(
                "UPDATE t12_drill.digest_subscriptions SET drill_due=:due, drill_job=:job "
                "WHERE tenant_id=:tenant AND id=:sid"
            ),
            dict(tenant=tenant, sid=sid, job=job.id, due=occurrence.next_due),
        )
        return job.id


async def reserve(claim: JobClaim):
    """Validate the real running attempt and freeze one private fixture batch. Never send."""
    async with async_session_maker() as db, db.begin():
        tenant, zone = await _lock_workspace(db)
        _require(
            isinstance(claim, JobClaim)
            and claim.tenant_id == tenant
            and claim.job_type == subscriptions.JOB_TYPE
            and claim.agent_task_id is None
            and claim.initiated_by_user_id is None,
            "native_claim_required",
        )
        job = await db.scalar(
            select(Job)
            .filter_by(status="running", task_run_id=None, initiated_by_user_id=None)
            .where(*JobManager._claim_predicates(Job, claim))
            .with_for_update()
        )
        _require(job is not None, "lost_attempt")
        row = await _admission(db, tenant, job.id)
        sub, cursor = await _subscription(db, tenant, zone, row.sid)
        occurrence = _pinned(sub, cursor, row)
        _require(not sub.last_error, "unresolved_history")
        async with subscriptions._principal(db, sub) as actor:
            if row.batch_id is not None:
                batch = await _receipt(db, sub, row.batch_id, occurrence)
                if batch.status == "pending":
                    visible = await subscriptions._analyses(db, sub, actor, occurrence.due_at)
                    _require(set(batch.analysis_ids).issubset({a.id for a in visible}), "analysis_access_changed")
                return {"batch_id": batch.id, "status": batch.status}
            start, end = occurrence.window
            # Never attach unproven, possibly manual history to this claim.
            conflict = await db.scalar(
                select(DigestSubscriptionBatch.id).filter_by(
                    tenant_id=tenant, subscription_id=sub.id, period_start=start, period_end=end
                )
            )
            _require(conflict is None, "unbound_window")
            rows = await subscriptions._analyses(db, sub, actor, occurrence.due_at)
            batch = DigestSubscriptionBatch(
                tenant_id=tenant,
                subscription_id=sub.id,
                period_start=start,
                period_end=end,
                analysis_ids=[a.id for a in rows],
                status="pending" if rows else "skipped",
            )
            if rows:
                snapshot = await create_snapshot_in_session(
                    db,
                    period=sub.period,
                    period_start=start,
                    period_end=end,
                    content="Synthetic digest: " + ", ".join(map(str, batch.analysis_ids)),
                )
                batch.run_id, batch.generation = snapshot.run_id, snapshot.generation
            db.add(batch)
            await db.flush()
            await db.execute(
                text(
                    "UPDATE t12_drill.digest_occurrence_drill SET batch_id=:batch "
                    "WHERE tenant_id=:tenant AND job_id=:job"
                ),
                dict(tenant=tenant, job=job.id, batch=batch.id),
            )
            return {"batch_id": batch.id, "status": batch.status}
