"""Production application path on a disposable PostgreSQL; no real traffic."""

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _execute_claimed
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
from app.models.notifications.digest_subscription import DigestSubscriptionOccurrence
from app.models.planner import TaskRun
from app.services.digest import native_subscriptions, subscriptions
from scripts.rehearse_task_fence import _check_target
from tests.jobs.test_p22_t55_digest_subscriptions_db import delivery as delivery
from tests.jobs.test_p22_t55_digest_subscriptions_db import expire_owned_admission_audit as expire_owned_admission_audit
from tests.jobs.test_p22_t55_digest_subscriptions_db import prepare
from tests.shared.legacy_enqueue import enqueue_legacy_job, tick_tenant
from tests.shared.legacy_schedules import AgentTask

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
ZONE = "Europe/Kirov"
DUE = datetime(2026, 12, 14, 6, tzinfo=timezone.utc)
LATE = datetime(2026, 12, 15, 0, 3, tzinfo=timezone.utc)
NEXT = DUE + timedelta(days=1)


@pytest.fixture(scope="module", autouse=True)
async def isolated_target():
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("private t12_drill socket required")
    async with async_session_maker() as session:
        await _check_target(session)


@pytest.fixture
async def native(workspace, vk_sources, delivery, monkeypatch):
    data = await prepare(workspace, vk_sources)
    monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", True)
    tenant_id = workspace.tenants[0].id
    async with async_session_maker() as session, session.begin():
        (await session.get(Tenant, tenant_id)).timezone = ZONE
        alias = await session.get(AgentTask, data.schedule_id)
        alias.is_active, alias.next_run_at = False, None
        sub = await session.get(DigestSubscription, data.sid)
        sub.native_epoch, sub.native_due_at, sub.native_timezone = uuid4().hex, DUE, ZONE
        run = await session.get(TaskRun, data.run_id)
        early = await session.get(AIAnalytics, data.analysis_id)
        run.created_at = early.created_at = DUE - timedelta(minutes=30)
        later = AIAnalytics(
            tenant_id=tenant_id,
            source_id=vk_sources[0],
            analysis_fingerprint="between-native-occurrences",
            created_at=DUE + timedelta(hours=1),
            summary_data={"summary": "Late analysis for the next period"},
        )
        session.add(later)
        await session.flush()
        data.later = later.id
        run.result = {
            "artifacts": {
                "analyze": [
                    *run.result["artifacts"]["analyze"],
                    {"kind": "analysis", "id": later.id, "source_ids": [vk_sources[0]]},
                ]
            }
        }
    yield data
    delivery.summary.assert_not_awaited()


async def _dispatch(job_id, now=LATE):
    job = await JobManager.claim_job(job_id, now=now)
    assert job is not None and job.agent_task_id is None
    return await _execute_claimed(job)


async def _simulate_retry(job_id, when, *, before_batch_settlement=False):
    # Synthetic replay of an already observed custody change; this is NOT a
    # production operator action or authority to retry an uncertain effect.
    async with async_session_maker() as session, session.begin():
        job = await session.get(Job, job_id)
        job.status, job.run_at = "pending", when
        if before_batch_settlement:
            # Recreate an interrupted acknowledgement: durable transport stays
            # confirmed, but the batch/worker completion has not committed.
            slot = await session.get(DigestSubscriptionOccurrence, job_id)
            batch = await session.get(DigestSubscriptionBatch, slot.batch_id)
            run = await session.get(DigestRun, batch.run_id)
            batch.status = run.status = "pending"


async def _stored(job_id):
    async with async_session_maker() as session:
        slot = await session.get(DigestSubscriptionOccurrence, job_id)
        batch = await session.get(DigestSubscriptionBatch, slot.batch_id)
        run = await session.get(DigestRun, batch.run_id)
        return batch, run


async def test_native_ticks_dispatch_and_reacquire_same_period(native, workspace, delivery):
    tenant = workspace.tenants[0].id
    with tenant_scope(tenant):
        a, b, legacy = await asyncio.gather(
            native_subscriptions.admit_due_subscription(native.sid, DUE, now=LATE),
            native_subscriptions.admit_due_subscription(native.sid, DUE, now=LATE),
            tick_tenant(tenant, now=LATE, tz=ZONE),
        )
        job_id = a or b
        assert (a is None) != (b is None) and legacy["enqueued"] == 0
        async with async_session_maker() as session, session.begin():
            job = await session.get(Job, job_id)
            assert job.payload == {} and job.run_at == LATE and job.initiated_by_user_id is None
            job.created_at = LATE
        assert (await _dispatch(job_id))["result"]["status"] == "sent"
        batch, run = await _stored(job_id)
        assert batch.period_start == batch.period_end == DUE.date() and batch.analysis_ids == [native.analysis_id]
        assert run.period_end == DUE.date() and run.agent_task_id is None
        delivery.send.assert_awaited_once()
        assert "Late analysis" not in delivery.send.await_args.args[1]
        await _simulate_retry(job_id, NEXT, before_batch_settlement=True)
        resumed = (await _dispatch(job_id, NEXT))["result"]
        assert resumed["status"] == "sent" and resumed["batch_id"] == batch.id
        same_batch, same_run = await _stored(job_id)
        assert (same_batch.id, same_batch.generation, same_run.id, same_run.delivery_state) == (
            batch.id,
            batch.generation,
            run.id,
            run.delivery_state,
        )
        delivery.send.assert_awaited_once()
        assert await native_subscriptions.admit_due_subscription(native.sid, DUE, now=NEXT) is None
        next_id = await native_subscriptions.admit_due_subscription(native.sid, NEXT, now=NEXT)
        assert (await _dispatch(next_id, NEXT))["result"]["status"] == "sent"
        next_batch, _ = await _stored(next_id)
        assert next_batch.period_end == NEXT.date() and next_batch.analysis_ids == [native.later]
        assert delivery.send.await_count == 2
        assert "Late analysis" in delivery.send.await_args.args[1]


async def test_unknown_part_never_replays_or_opens_next_period(native, workspace, delivery):
    delivery.send.return_value = {"outcome": "uncertain"}
    with tenant_scope(workspace.tenants[0].id):
        job_id = await native_subscriptions.admit_due_subscription(native.sid, DUE, now=LATE)
        await _dispatch(job_id)
        batch, run = await _stored(job_id)
        assert batch.status == "failed" and run.delivery_state["targets"][0]["parts"][0]["status"] == "uncertain"
        delivery.send.assert_awaited_once()
        await _simulate_retry(job_id, NEXT)
        await _dispatch(job_id, NEXT)
        delivery.send.assert_awaited_once()
        same_batch, same_run = await _stored(job_id)
        assert same_batch.id == batch.id and same_run.delivery_state == run.delivery_state
        with pytest.raises(PermissionError, match="subscription_occurrence_requires_review"):
            await native_subscriptions.admit_due_subscription(native.sid, NEXT, now=NEXT)


@pytest.mark.parametrize("changed", ["principal", "legacy_rearmed", "zone", "paused", "flag"])
async def test_stale_native_job_cannot_send(native, workspace, delivery, monkeypatch, changed):
    tenant_id = workspace.tenants[0].id
    with tenant_scope(tenant_id):
        job_id = await native_subscriptions.admit_due_subscription(native.sid, DUE, now=LATE)
        async with async_session_maker() as session, session.begin():
            if changed == "principal":
                (await session.get(User, workspace.user.id)).is_active = False
            elif changed == "legacy_rearmed":
                (await session.get(AgentTask, native.schedule_id)).is_active = True
            elif changed == "zone":
                (await session.get(Tenant, tenant_id)).timezone = "UTC"
            elif changed == "paused":
                with workspace.scope():
                    await subscriptions.configure(session, native.task.id, "no", timezone_name=ZONE)
            else:
                monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", False)
        await _dispatch(job_id)
        delivery.send.assert_not_awaited()
        async with async_session_maker() as session:
            assert (
                await session.scalar(select(DigestSubscriptionBatch.id).filter_by(subscription_id=native.sid)) is None
            )


async def test_forged_payload_and_legacy_manual_do_not_take_the_window(native, workspace, delivery):
    with tenant_scope(workspace.tenants[0].id):
        for alias in (None, native.schedule_id):
            enqueue = JobManager().enqueue if alias is None else enqueue_legacy_job
            job = await enqueue(
                subscriptions.JOB_TYPE,
                agent_task_id=alias,
                payload={"subscription_id": native.sid, "due_at": DUE.isoformat()},
                initiated_by_user_id=workspace.user.id if alias is not None else None,
                run_at=LATE,
            )
            if alias is None:
                await _dispatch(job.id)
            else:
                legacy = await JobManager.claim_job(job.id, now=LATE)
                assert legacy is not None
                await _execute_claimed(legacy)
        delivery.send.assert_not_awaited()
    with tenant_scope(workspace.tenants[1].id):
        assert await native_subscriptions.admit_due_subscription(native.sid, DUE, now=LATE) is None


async def test_revoke_recipient_after_reservation_before_transport(native, workspace, delivery, monkeypatch):
    from app.services.digest import job_delivery

    tenant = workspace.tenants[0].id
    publish = job_delivery.publish_checkpoint

    async def change_before_transport(run_id, generation, alive):
        async with async_session_maker() as session, session.begin():
            channel = await session.scalar(select(TenantChannel).filter_by(tenant_id=tenant))
            channel.is_digest_target = False
        return await publish(run_id, generation, alive)

    monkeypatch.setattr(job_delivery, "publish_checkpoint", change_before_transport)
    with tenant_scope(tenant):
        job_id = await native_subscriptions.admit_due_subscription(native.sid, DUE, now=LATE)
        await _dispatch(job_id)
    delivery.send.assert_not_awaited()
    batch, run = await _stored(job_id)
    assert batch.status == "failed"
    assert run.delivery_state["targets"][0]["parts"][0]["status"] == "blocked"


async def test_empty_period_is_settled_without_any_digest_run(native, workspace, delivery):
    with tenant_scope(workspace.tenants[0].id):
        job_id = await native_subscriptions.admit_due_subscription(native.sid, DUE, now=LATE)
        async with async_session_maker() as session, session.begin():
            (await session.get(TaskRun, native.run_id)).result = {}
        outcome = await _dispatch(job_id)
        assert outcome["result"]["status"] == "skipped"
        async with async_session_maker() as session:
            slot = await session.get(DigestSubscriptionOccurrence, job_id)
            batch = await session.get(DigestSubscriptionBatch, slot.batch_id)
            assert batch.status == "skipped" and batch.run_id is None and batch.analysis_ids == []
        assert await native_subscriptions.admit_due_subscription(native.sid, NEXT, now=NEXT) is not None
    delivery.send.assert_not_awaited()


async def test_populated_native_downgrade_refuses_before_ddl(native, workspace):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = import_module("tests.fixtures.historical.versions.0179_p22t98_native_digest")

    with tenant_scope(workspace.tenants[0].id):
        job_id = await native_subscriptions.admit_due_subscription(native.sid, DUE, now=LATE)

    def refused(connection):
        with Operations.context(MigrationContext.configure(connection)):
            with pytest.raises(RuntimeError, match="Native digest history requires confirmed reversal"):
                migration.downgrade()

    async with async_session_maker() as session, session.begin():
        connection = await session.connection()
        await connection.run_sync(refused)
        assert await session.get(DigestSubscriptionOccurrence, job_id) is not None
        assert (await session.get(DigestSubscription, native.sid)).native_due_at == NEXT


async def test_same_alias_rearm_and_restore_invalidates_the_running_attempt(native, workspace, delivery, monkeypatch):
    from app.services.digest import job_delivery

    publish = job_delivery.publish_checkpoint

    async def change_before_transport(run_id, generation, alive):
        for active in (True, False):
            async with async_session_maker() as session, session.begin():
                (await session.get(AgentTask, native.schedule_id)).is_active = active
        return await publish(run_id, generation, alive)

    monkeypatch.setattr(job_delivery, "publish_checkpoint", change_before_transport)
    with tenant_scope(workspace.tenants[0].id):
        job_id = await native_subscriptions.admit_due_subscription(native.sid, DUE, now=LATE)
        await _dispatch(job_id)
    delivery.send.assert_not_awaited()
    batch, run = await _stored(job_id)
    assert batch.status == "pending" and run.delivery_state["targets"][0]["parts"][0]["status"] == "pending"
