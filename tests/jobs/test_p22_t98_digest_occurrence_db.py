"""Socket-only 0178 drill. Real queue, period reservations and receipts, no worker transport."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import JobClaim, OutcomeAck
from app.models import (
    AIAnalytics,
    DigestRun,
    DigestSubscription,
    DigestSubscriptionBatch,
    Job,
    Tenant,
    TenantChannel,
    User,
)
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun
from app.services.digest import subscriptions
from app.services.digest.checkpoints import transition
from scripts import rehearse_digest_occurrence as drill
from scripts.rehearse_task_fence import _check_target
from tests.jobs.test_p22_t55_digest_subscriptions_db import delivery as delivery
from tests.jobs.test_p22_t55_digest_subscriptions_db import expire_owned_admission_audit as expire_owned_admission_audit
from tests.jobs.test_p22_t55_digest_subscriptions_db import prepare
from tests.shared.legacy_enqueue import tick_tenant
from tests.shared.legacy_schedules import AgentTask

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
ZONE = "Europe/Kirov"
DUE = datetime(2026, 12, 14, 6, tzinfo=timezone.utc)
LATE = datetime(2026, 12, 15, 0, 3, tzinfo=timezone.utc)
NEXT = DUE + timedelta(days=1)


@pytest.fixture(scope="module", autouse=True)
async def isolated_target():
    # Run this before the function-scoped workspace or channel fixtures.
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("private t12_drill socket required")
    async with async_session_maker() as db:
        await _check_target(db)


@pytest.fixture
async def native(workspace, vk_sources, delivery):
    data = await prepare(workspace, vk_sources)
    tenant = workspace.tenants[0].id
    async with async_session_maker() as db, db.begin():
        await _check_target(db)
        # The rehearsal starts with a single fresh synthetic subscription. No
        # other writer, migration, global worker, real delivery or manual job.
        await db.execute(
            text(
                "ALTER TABLE t12_drill.digest_subscriptions ALTER COLUMN schedule_id DROP NOT NULL, "
                "ADD COLUMN drill_due timestamptz, ADD COLUMN drill_zone text, "
                "ADD COLUMN drill_job integer UNIQUE REFERENCES t12_drill.jobs(id)"
            )
        )
        await db.execute(
            text(
                "CREATE TABLE t12_drill.digest_occurrence_drill ("
                "tenant_id integer NOT NULL, sid integer NOT NULL, job_id integer PRIMARY KEY REFERENCES t12_drill.jobs(id),"
                "task_id integer NOT NULL, creator_id integer NOT NULL, period text NOT NULL, zone text NOT NULL, "
                "due timestamptz NOT NULL, batch_id integer UNIQUE REFERENCES t12_drill.digest_subscription_batches(id), "
                "FOREIGN KEY(tenant_id,sid) REFERENCES t12_drill.digest_subscriptions(tenant_id,id), UNIQUE(tenant_id,sid,due))"
            )
        )
        (await db.get(Tenant, tenant)).timezone = ZONE
        # The old scheduler may tick but the withdrawn preset cannot fire.
        legacy = await db.get(AgentTask, data.schedule_id)
        legacy.is_active, legacy.next_run_at = False, None
        await db.execute(
            text(
                "UPDATE t12_drill.digest_subscriptions SET schedule_id=NULL, drill_zone=:zone, drill_due=:due "
                "WHERE tenant_id=:tenant AND id=:sid"
            ),
            dict(zone=ZONE, due=DUE, tenant=tenant, sid=data.sid),
        )
        run = await db.get(TaskRun, data.run_id)
        early = await db.get(AIAnalytics, data.analysis_id)
        run.created_at = early.created_at = DUE - timedelta(minutes=30)
        later = AIAnalytics(
            tenant_id=tenant,
            source_id=vk_sources[0],
            analysis_fingerprint="later-occurrence",
            created_at=DUE + timedelta(hours=1),
            summary_data={"summary": "After the scheduled cutoff"},
        )
        db.add(later)
        await db.flush()
        data.later = later.id
        run.result = {
            "artifacts": {
                "analyze": [
                    *run.result["artifacts"]["analyze"],
                    {"kind": "analysis", "id": later.id, "source_ids": [vk_sources[0]]},
                ]
            }
        }
    try:
        yield data
        delivery.send.assert_not_awaited()
        delivery.summary.assert_not_awaited()
    finally:
        async with async_session_maker() as db, db.begin():
            await _check_target(db)
            await db.execute(text("DROP TABLE t12_drill.digest_occurrence_drill"))
            await db.execute(
                text(
                    "UPDATE t12_drill.digest_subscriptions SET schedule_id=:alias WHERE tenant_id=:tenant AND id=:sid"
                ),
                dict(alias=data.schedule_id, tenant=tenant, sid=data.sid),
            )
            await db.execute(
                text(
                    "ALTER TABLE t12_drill.digest_subscriptions DROP COLUMN drill_due, DROP COLUMN drill_job, "
                    "DROP COLUMN drill_zone, ALTER COLUMN schedule_id SET NOT NULL"
                )
            )


async def _claim(job_id, now=LATE):
    job = await JobManager.claim_job(job_id, now=now)
    assert job is not None and job.agent_task_id is None
    return JobClaim.capture(job)


async def _checkpoint(reservation, outcome):
    # Simulate ONLY the external outcome; no real producer, dispatcher or HTTP.
    async with async_session_maker() as db, db.begin():
        batch = await db.get(DigestSubscriptionBatch, reservation["batch_id"])
        run = await db.get(DigestRun, batch.run_id)
        state = transition(run.delivery_state, 0, 0, "in_flight")
        if outcome != "in_flight":
            state = transition(state, 0, 0, outcome, message_id="synthetic" if outcome == "sent" else None)
        run.delivery_state = state
        if outcome == "sent":
            batch.status = run.status = "sent"
        return run.id, state


async def test_delayed_competing_ticks_restart_and_next_period(native, workspace):
    tenant = workspace.tenants[0].id
    with tenant_scope(tenant):
        assert await drill.admit(native.sid, DUE, now=DUE - timedelta(seconds=1)) is None
        a, b, old = await asyncio.gather(
            drill.admit(native.sid, DUE, now=LATE),
            drill.admit(native.sid, DUE, now=LATE),
            tick_tenant(tenant, now=LATE, tz=ZONE),
        )
        assert old["enqueued"] == 0 and (a is None) != (b is None)
        job_id = a or b
        async with async_session_maker() as db, db.begin():
            job = await db.get(Job, job_id)
            assert job.run_at == LATE and job.payload == {} and job.initiated_by_user_id is None
            job.created_at = LATE
        winners = await asyncio.gather(JobManager.claim_job(job_id, now=LATE), JobManager.claim_job(job_id, now=LATE))
        assert sum(job is not None for job in winners) == 1
        first = JobClaim.capture(next(job for job in winners if job is not None))
        reservation = await drill.reserve(first)
        assert reservation["status"] == "pending"
        with pytest.raises(RuntimeError, match="drain_required"):
            await drill.admit(native.sid, NEXT, now=NEXT)
        async with async_session_maker() as db:
            batch = await db.get(DigestSubscriptionBatch, reservation["batch_id"])
            assert batch.period_start == batch.period_end == DUE.date()
            assert batch.analysis_ids == [native.analysis_id]
            original = (batch.id, batch.run_id, batch.generation)
        retry = await JobManager().mark_failed(job_id, "synthetic restart", claim=first)
        assert retry.acknowledgement is OutcomeAck.RETRY
        async with async_session_maker() as db:
            retry_at = (await db.get(Job, job_id)).run_at
        second = await _claim(job_id, max(retry_at, NEXT) + timedelta(hours=1))
        with pytest.raises(RuntimeError, match="lost_attempt"):
            await drill.reserve(first)
        assert await drill.reserve(second) == reservation
        run_id, ledger = await _checkpoint(reservation, "sent")
        completed = await drill.reserve(second)
        assert completed == {**reservation, "status": "sent"}
        assert (await JobManager().mark_done(job_id, completed, claim=second)).acknowledgement is OutcomeAck.DONE
        assert await drill.admit(native.sid, DUE, now=NEXT) is None
        following = await _claim(await drill.admit(native.sid, NEXT, now=NEXT), NEXT)
        next_batch = await drill.reserve(following)
        async with async_session_maker() as db:
            previous = await db.get(DigestSubscriptionBatch, original[0])
            assert (previous.id, previous.run_id, previous.generation) == original
            assert (await db.get(DigestRun, run_id)).delivery_state == ledger
            batch = await db.get(DigestSubscriptionBatch, next_batch["batch_id"])
            assert batch.period_start == batch.period_end == NEXT.date()
            assert batch.analysis_ids == [native.later]


async def test_empty_occurrence_and_replay(native, workspace):
    with tenant_scope(workspace.tenants[0].id):
        async with async_session_maker() as db, db.begin():
            (await db.get(TaskRun, native.run_id)).result = {}
        claim = await _claim(await drill.admit(native.sid, DUE, now=LATE))
        empty = await drill.reserve(claim)
        assert empty["status"] == "skipped" and await drill.reserve(claim) == empty
        async with async_session_maker() as db:
            batch = await db.get(DigestSubscriptionBatch, empty["batch_id"])
            assert batch.run_id is None and batch.analysis_ids == []


@pytest.mark.parametrize("outcome", ["in_flight", "uncertain"])
async def test_unsettled_parts_are_not_replayed(native, workspace, outcome):
    with tenant_scope(workspace.tenants[0].id):
        claim = await _claim(await drill.admit(native.sid, DUE, now=LATE))
        reservation = await drill.reserve(claim)
        run_id, ledger = await _checkpoint(reservation, outcome)
        with pytest.raises(RuntimeError, match="requires_review"):
            await drill.reserve(claim)
        async with async_session_maker() as db:
            assert (await db.get(DigestRun, run_id)).delivery_state == ledger


async def test_unbound_job_or_foreign_workspace_never_identifies_subscription(native, workspace):
    with tenant_scope(workspace.tenants[0].id):
        job = await JobManager().enqueue(subscriptions.JOB_TYPE, payload={"subscription_id": native.sid}, run_at=LATE)
        with pytest.raises(RuntimeError, match="missing_occurrence"):
            await drill.reserve(await _claim(job.id))
        manual = await JobManager().enqueue(subscriptions.JOB_TYPE, initiated_by_user_id=workspace.user.id, run_at=LATE)
        with pytest.raises(RuntimeError, match="native_claim_required"):
            await drill.reserve(await _claim(manual.id))
        claim = await _claim(await drill.admit(native.sid, DUE, now=LATE))
    with tenant_scope(workspace.tenants[1].id):
        with pytest.raises(RuntimeError, match="native_subscription_required"):
            await drill.admit(native.sid, DUE, now=LATE)
        with pytest.raises(RuntimeError, match="native_claim_required"):
            await drill.reserve(claim)


async def test_recheck_creator_before_reservation(native, workspace):
    with tenant_scope(workspace.tenants[0].id):
        claim = await _claim(await drill.admit(native.sid, DUE, now=LATE))
        async with async_session_maker() as db, db.begin():
            (await db.get(User, workspace.user.id)).is_active = False
        with pytest.raises(PermissionError, match="subscription_principal_unavailable"):
            await drill.reserve(claim)
        async with async_session_maker() as db:
            assert await db.scalar(select(DigestSubscriptionBatch.id).filter_by(subscription_id=native.sid)) is None


@pytest.mark.parametrize(
    "change,reason",
    [
        ("period", "occurrence_changed"),
        ("zone", "timezone_changed"),
        ("recipient", "recipient_changed"),
        ("paused", "native_subscription_required"),
    ],
)
async def test_refuse_drift_before_reusing_pending_batch(native, workspace, change, reason):
    tenant = workspace.tenants[0].id
    with tenant_scope(tenant):
        claim = await _claim(await drill.admit(native.sid, DUE, now=LATE))
        await drill.reserve(claim)
        async with async_session_maker() as db, db.begin():
            if change == "period":
                (await db.get(DigestSubscription, native.sid)).period = "week"
            elif change == "zone":
                (await db.get(Tenant, tenant)).timezone = "UTC"
            elif change == "recipient":
                channel = await db.scalar(select(TenantChannel).filter_by(tenant_id=tenant))
                channel.is_active = False
            else:
                (await db.get(DigestSubscription, native.sid)).is_active = False
        with pytest.raises(RuntimeError, match=reason):
            await drill.reserve(claim)


async def test_refuse_inheriting_existing_history_without_transfer(native, workspace):
    tenant = workspace.tenants[0].id
    previous = (DUE - timedelta(days=1)).date()
    with tenant_scope(tenant):
        async with async_session_maker() as db, db.begin():
            db.add(
                DigestSubscriptionBatch(
                    tenant_id=tenant,
                    subscription_id=native.sid,
                    period_start=previous,
                    period_end=previous,
                    status="skipped",
                    analysis_ids=[],
                )
            )
        with pytest.raises(RuntimeError, match="unbound_history"):
            await drill.admit(native.sid, DUE, now=LATE)
        async with async_session_maker() as db:
            assert await db.scalar(select(Job.id).filter_by(tenant_id=tenant, job_type=subscriptions.JOB_TYPE)) is None
