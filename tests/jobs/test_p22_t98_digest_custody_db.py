"""Committed native custody and reversal; private PG with fixture transport only."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.dispatcher import _execute_claimed
from app.models import (
    AgentTask,
    AIAnalytics,
    DigestRun,
    DigestSubscription,
    DigestSubscriptionBatch,
    Job,
    Tenant,
    TenantChannel,
    User,
)
from app.models.billing.billing import PersonalBillingAccount
from app.models.managers.job_manager import JobManager
from app.models.notifications.digest_subscription import DigestSubscriptionOccurrence
from app.models.planner import TaskRun
from app.services.digest import subscriptions
from app.services.digest.native_custody import move_digest_custody
from app.services.digest.native_subscriptions import admit_due_subscription
from app.tasks.runner import tick_tenant
from scripts.rehearse_task_fence import _check_target
from tests.jobs.test_p22_t55_digest_subscriptions_db import delivery as delivery
from tests.jobs.test_p22_t55_digest_subscriptions_db import expire_owned_admission_audit as expire_owned_admission_audit
from tests.jobs.test_p22_t55_digest_subscriptions_db import prepare
from tests.shared.payer_cleanup import purge_task_payer_consents

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
UTC = timezone.utc
ZONE = "Europe/Kirov"
DUE = datetime(2026, 12, 14, 6, tzinfo=UTC)
BEFORE = DUE - timedelta(hours=1)
LATE = DUE + timedelta(hours=18, minutes=4)
NEXT = DUE + timedelta(days=1)


@pytest.fixture
async def custody(workspace, vk_sources, delivery, monkeypatch):
    async with async_session_maker() as db:
        await _check_target(db)
    monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", True)
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    prepared = await prepare(workspace, vk_sources)
    prepared.tenant = workspace.tenants[0].id
    async with async_session_maker() as db, db.begin():
        tenant = await db.get(Tenant, prepared.tenant)
        alias = await db.get(AgentTask, prepared.schedule_id)
        run = await db.get(TaskRun, prepared.run_id)
        early = await db.get(AIAnalytics, prepared.analysis_id)
        tenant.timezone = ZONE
        alias.next_run_at = DUE
        run.created_at = early.created_at = DUE - timedelta(minutes=30)
        later = AIAnalytics(
            tenant_id=prepared.tenant,
            source_id=vk_sources[0],
            analysis_fingerprint="later-custody-window",
            created_at=DUE + timedelta(minutes=30),
            summary_data={"summary": "First unconsumed analysis"},
        )
        db.add(later)
        await db.flush()
        prepared.later_id = later.id
        run.result = {
            "artifacts": {
                "analyze": [
                    *run.result["artifacts"]["analyze"],
                    {"kind": "analysis", "id": later.id, "source_ids": [vk_sources[0]]},
                ]
            }
        }
    with workspace.scope():
        account = await PersonalBillingAccount.objects.configure_self("1.00")
        prepared.account_id = account.id
        await PersonalBillingAccount.objects.consent_task_payer(prepared.schedule_id)
    try:
        yield prepared
    finally:
        await purge_task_payer_consents(prepared.tenant)
        async with async_session_maker() as db, db.begin():
            await db.delete(await db.get(PersonalBillingAccount, prepared.account_id))


async def _state(case):
    async with async_session_maker() as db:
        sub = await db.get(DigestSubscription, case.sid)
        alias = await db.get(AgentTask, case.schedule_id)
        return {
            "identity": (sub.id, sub.tenant_id, sub.task_id, sub.schedule_id, sub.creator_id, sub.period),
            "alias": (alias.is_active, alias.next_run_at),
            "cursor": (sub.native_epoch, sub.native_due_at, sub.native_timezone, sub.native_last_job_id),
        }


async def _legacy_tick(case, due):
    return await AgentTask.objects._admit_task_run(
        task_id=case.schedule_id, now=due, scheduled=True, expected_next_run_at=due, timezone_name=ZONE
    )


async def _execute(job_id, *, clock):
    job = await JobManager.claim_job(job_id, now=clock)
    assert job is not None
    return await _execute_claimed(job)


async def _frozen_delivery(case):
    async with async_session_maker() as db:
        occurrence = await db.scalar(
            select(DigestSubscriptionOccurrence).filter_by(tenant_id=case.tenant, subscription_id=case.sid, due_at=DUE)
        )
        assert occurrence is not None
        batch = await db.get(DigestSubscriptionBatch, occurrence.batch_id)
        assert batch is not None
        run = await db.get(DigestRun, batch.run_id)
        assert run is not None
        return (
            native_receipt(occurrence),
            (batch.id, batch.status, batch.period_start, batch.period_end, batch.generation, batch.analysis_ids),
            (run.id, run.agent_task_id, run.status, run.period_start, run.period_end, run.delivery_state),
        )


def native_receipt(row):
    return (row.job_id, row.tenant_id, row.subscription_id, row.due_at, row.epoch, row.batch_id, row.creator_id)


async def test_no_run_handoff_reverse_restores_identical_due_and_one_old_writer(custody, workspace, delivery):
    original = await _state(custody)
    with workspace.scope():
        assert await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE) == DUE
        staged = await _state(custody)
        assert staged["identity"] == original["identity"]
        assert staged["alias"] == (False, None) and staged["cursor"][1:] == (DUE, ZONE, None)
        assert await _legacy_tick(custody, DUE) is None
        assert await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE, reverse=True) == DUE
        assert await _state(custody) == original
        with pytest.raises(PermissionError, match="native_cursor_changed"):
            await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE, reverse=True)
        assert await admit_due_subscription(custody.sid, DUE, now=DUE) is None
        old = await _legacy_tick(custody, DUE)
        assert old and old["job"].agent_task_id == custody.schedule_id
        assert await _legacy_tick(custody, DUE) is None
    delivery.send.assert_not_awaited()
    delivery.summary.assert_not_awaited()


async def test_confirmed_handoff_reverse_retains_receipts_and_delivers_only_next_window(custody, workspace, delivery):
    original = await _state(custody)
    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
        first, second, old = await asyncio.gather(
            admit_due_subscription(custody.sid, DUE, now=LATE),
            admit_due_subscription(custody.sid, DUE, now=LATE),
            _legacy_tick(custody, DUE),
        )
        assert old is None and (first is None) != (second is None)
        job_id = first or second
        staged = await _state(custody)
        assert staged["cursor"][1:] == (NEXT, ZONE, job_id)
        with pytest.raises(PermissionError, match="requires_drain"):
            await move_digest_custody(custody.sid, expected_due=NEXT, now=LATE, reverse=True)
        assert await _state(custody) == staged

    done = await _execute(job_id, clock=LATE)
    assert done["result"]["status"] == "sent"
    receipt = await _frozen_delivery(custody)
    assert receipt[0][0] == job_id and receipt[0][3] == DUE
    assert receipt[1][2:4] == (DUE.date(), DUE.date()) and receipt[1][-1] == [custody.analysis_id]
    assert receipt[2][1] is None
    delivery.send.assert_awaited_once()
    delivery.summary.assert_not_awaited()

    with workspace.scope():
        assert await admit_due_subscription(custody.sid, DUE, now=LATE) is None
        assert await move_digest_custody(custody.sid, expected_due=NEXT, now=LATE, reverse=True) == NEXT
        restored = await _state(custody)
        assert restored["identity"] == original["identity"]
        assert restored["alias"] == (True, NEXT) and restored["cursor"] == (None, None, None, None)
        assert await _frozen_delivery(custody) == receipt
        assert await _legacy_tick(custody, DUE) is None
        assert await admit_due_subscription(custody.sid, NEXT, now=NEXT) is None
        successor = await _legacy_tick(custody, NEXT)
        assert successor and successor["job"].agent_task_id == custody.schedule_id
    successor_id = successor["job"].id
    second_result = await _execute(successor_id, clock=NEXT)
    assert second_result["result"]["status"] == "sent"
    async with async_session_maker() as db:
        second_batch = await db.get(DigestSubscriptionBatch, second_result["result"]["batch_id"])
        assert second_batch.analysis_ids == [custody.later_id] and second_batch.period_start == NEXT.date()
    assert await _frozen_delivery(custody) == receipt
    assert delivery.send.await_count == 2


async def test_skipped_period_reverses_without_any_delivery_target(custody, workspace, delivery):
    async with async_session_maker() as db, db.begin():
        (await db.get(TaskRun, custody.run_id)).result = {"artifacts": {"analyze": []}}
    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
        job_id = await admit_due_subscription(custody.sid, DUE, now=LATE)
    assert job_id is not None
    outcome = await _execute(job_id, clock=LATE)
    assert outcome["result"]["status"] == "skipped"
    async with async_session_maker() as db:
        batch = await db.get(DigestSubscriptionBatch, outcome["result"]["batch_id"])
        assert (batch.tenant_id, batch.subscription_id, batch.status) == (custody.tenant, custody.sid, "skipped")
        assert (batch.run_id, batch.generation, batch.analysis_ids) == (None, None, [])
        assert await db.scalar(select(DigestRun.id).filter_by(tenant_id=custody.tenant).limit(1)) is None
    with workspace.scope():
        assert await move_digest_custody(custody.sid, expected_due=NEXT, now=LATE, reverse=True) == NEXT
        assert (await _state(custody))["alias"] == (True, NEXT)
        assert await _legacy_tick(custody, DUE) is None
    delivery.send.assert_not_awaited()
    delivery.summary.assert_not_awaited()


async def test_uncertain_part_stays_held_without_redelivery(custody, workspace, delivery):
    delivery.send.return_value = {"outcome": "uncertain"}
    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
        job_id = await admit_due_subscription(custody.sid, DUE, now=LATE)
    assert job_id is not None
    await _execute(job_id, clock=LATE)
    receipt = await _frozen_delivery(custody)
    staged = await _state(custody)
    assert receipt[1][1] == "failed" and receipt[2][-1]["targets"][0]["parts"][0]["status"] == "uncertain"
    with workspace.scope():
        with pytest.raises(PermissionError):
            await move_digest_custody(custody.sid, expected_due=NEXT, now=LATE, reverse=True)
        assert await _state(custody) == staged
        assert await _frozen_delivery(custody) == receipt
        assert await _legacy_tick(custody, NEXT) is None
    delivery.send.assert_awaited_once()
    delivery.summary.assert_not_awaited()


async def test_foreign_claim_revoked_payer_and_changed_alias_hold_unchanged(custody, workspace, delivery):
    original = await _state(custody)
    with workspace.scope(1):
        with pytest.raises(PermissionError):
            await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
    with workspace.scope():
        foreign_work = await JobManager().enqueue("prune")
        with pytest.raises(PermissionError, match="requires_drain"):
            await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
    assert await _state(custody) == original

    async with async_session_maker() as db, db.begin():
        pending = await db.get(Job, foreign_work.id)
        alias = await db.get(AgentTask, custody.schedule_id)
        await db.delete(pending)
        alias.cron_expr = "0 9 * * 1"
    with workspace.scope():
        with pytest.raises(PermissionError):
            await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
    assert await _state(custody) == original

    async with async_session_maker() as db, db.begin():
        (await db.get(AgentTask, custody.schedule_id)).cron_expr = "0 9 * * *"
    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
    staged = await _state(custody)
    async with async_session_maker() as db, db.begin():
        (await db.get(PersonalBillingAccount, custody.account_id)).is_active = False
    with workspace.scope():
        with pytest.raises(PermissionError, match="payer_denied"):
            await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE, reverse=True)
    assert await _state(custody) == staged
    delivery.send.assert_not_awaited()


async def test_explicit_tenant_tick_delivers_two_only_at_committed_due_instants(
    custody, workspace, delivery, monkeypatch
):
    original = await _state(custody)

    async def tick(clock, subscription_id=custody.sid):
        return await tick_tenant(custody.tenant, now=clock, tz=ZONE, isolated_digest_subscription_id=subscription_id)

    with workspace.scope():
        assert await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE) == DUE
        assert await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE, reverse=True) == DUE
        assert await _state(custody) == original
        assert await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE) == DUE

        staged = await _state(custody)
        assert (await tick_tenant(custody.tenant, now=LATE, tz=ZONE))["enqueued"] == 0
        assert (await tick(BEFORE))["enqueued"] == 0
        monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", False)
        assert (await tick(LATE))["enqueued"] == 0
        monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", True)
        assert await _state(custody) == staged
        assert (await tick(LATE, custody.sid + 100000))["enqueued"] == 0
        with workspace.scope(1):
            unrelated = await tick_tenant(
                workspace.tenants[1].id, now=LATE, tz=ZONE, isolated_digest_subscription_id=custody.sid
            )
        assert unrelated == {"due": 0, "enqueued": 0, "failed": 0}
        assert await _state(custody) == staged

        first, competing = await asyncio.gather(tick(LATE), tick(LATE))
        assert sorted(item["enqueued"] for item in (first, competing)) == [0, 1]
        after_first = await _state(custody)
        first_id = after_first["cursor"][-1]
        assert first_id is not None and after_first["cursor"][1] == NEXT
        assert (await tick(LATE))["enqueued"] == 0
        held = await tick(NEXT)
        assert held == {"due": 1, "enqueued": 0, "failed": 1}
        assert await _state(custody) == after_first

    delivery.send.assert_not_awaited()
    result1 = (await _execute(first_id, clock=LATE))["result"]
    assert result1["status"] == "sent"
    first_receipt = await _frozen_delivery(custody)
    assert first_receipt[0][3] == DUE and first_receipt[1][-1] == [custody.analysis_id]
    delivery.send.assert_awaited_once()

    with workspace.scope():
        assert await _legacy_tick(custody, NEXT) is None
        second = await tick(NEXT)
        assert second == {"due": 1, "enqueued": 1, "failed": 0}
        after_second = await _state(custody)
        second_id = after_second["cursor"][-1]
        next_unconsumed = NEXT + timedelta(days=1)
        assert second_id not in (None, first_id)
        assert after_second["alias"] == (False, None) and after_second["cursor"][1] == next_unconsumed
        assert (await tick(NEXT))["enqueued"] == 0

    result2 = (await _execute(second_id, clock=NEXT))["result"]
    assert result2["status"] == "sent" and result2["batch_id"] != result1["batch_id"]
    async with async_session_maker() as db:
        first_slot = await db.get(DigestSubscriptionOccurrence, first_id)
        second_slot = await db.get(DigestSubscriptionOccurrence, second_id)
        first_batch = await db.get(DigestSubscriptionBatch, first_slot.batch_id)
        first_run = await db.get(DigestRun, first_batch.run_id)
        second_batch = await db.get(DigestSubscriptionBatch, second_slot.batch_id)
        assert native_receipt(first_slot) == first_receipt[0]
        assert first_run.delivery_state == first_receipt[2][-1]
        assert (second_slot.due_at, second_batch.analysis_ids) == (NEXT, [custody.later_id])
        assert (await db.get(Job, second_id)).agent_task_id is None
    assert delivery.send.await_count == 2
    delivery.summary.assert_not_awaited()
    with workspace.scope():
        with pytest.raises(PermissionError, match="missing_native_receipt"):
            await move_digest_custody(custody.sid, expected_due=next_unconsumed, now=NEXT, reverse=True)
        assert await _state(custody) == after_second


async def test_explicit_tenant_tick_holds_a_staged_cursor_after_payer_revocation(custody, workspace, delivery):
    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
        before = await _state(custody)
        async with async_session_maker() as db, db.begin():
            (await db.get(PersonalBillingAccount, custody.account_id)).is_active = False
        stats = await tick_tenant(custody.tenant, now=LATE, tz=ZONE, isolated_digest_subscription_id=custody.sid)
        assert stats == {"due": 1, "enqueued": 0, "failed": 1}
        assert await _state(custody) == before
    delivery.send.assert_not_awaited()


async def test_explicit_tenant_tick_holds_busy_cursor_and_releases_outer_locks(custody, workspace, delivery):
    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
        before = await _state(custody)
        async with async_session_maker() as locker, locker.begin():
            # An ordinary independent row holder, not a worker or lock cycle.
            claim = select(DigestSubscription.id).where(
                DigestSubscription.tenant_id == custody.tenant, DigestSubscription.id == custody.sid
            )
            assert await locker.scalar(claim.with_for_update()) == custody.sid
            result = await asyncio.wait_for(
                tick_tenant(custody.tenant, now=LATE, tz=ZONE, isolated_digest_subscription_id=custody.sid),
                timeout=5,
            )
            assert result == {"due": 1, "enqueued": 0, "failed": 1}
            assert await _state(custody) == before
            async with async_session_maker() as observer, observer.begin():
                # The isolated tick released its actor and workspace locks
                # before reporting HOLD, even while the cursor is still busy.
                assert (
                    await observer.scalar(
                        select(User.id).where(User.id == workspace.user.id).with_for_update(nowait=True)
                    )
                    == workspace.user.id
                )
                assert (
                    await observer.scalar(
                        select(Tenant.id).where(Tenant.id == custody.tenant).with_for_update(nowait=True)
                    )
                    == custody.tenant
                )
                assert (
                    await observer.scalar(
                        select(Job.id).where(Job.tenant_id == custody.tenant, Job.job_type == subscriptions.JOB_TYPE)
                    )
                    is None
                )
                assert (
                    await observer.scalar(
                        select(DigestSubscriptionOccurrence.job_id).filter_by(
                            tenant_id=custody.tenant, subscription_id=custody.sid
                        )
                    )
                    is None
                )
        retries = await tick_tenant(custody.tenant, now=LATE, tz=ZONE, isolated_digest_subscription_id=custody.sid)
        assert retries == {"due": 1, "enqueued": 1, "failed": 0}
        assert (await _state(custody))["cursor"][1] == NEXT
    delivery.send.assert_not_awaited()


async def _run_explicit_native_window(custody, workspace, clock):
    with workspace.scope():
        stats = await tick_tenant(custody.tenant, now=clock, tz=ZONE, isolated_digest_subscription_id=custody.sid)
        assert stats == {"due": 1, "enqueued": 1, "failed": 0}
        job_id = (await _state(custody))["cursor"][-1]
    return (await _execute(job_id, clock=clock))["result"]


async def _native_history(custody):
    records = []
    async with async_session_maker() as db:
        slots = (
            await db.scalars(
                select(DigestSubscriptionOccurrence)
                .filter_by(tenant_id=custody.tenant, subscription_id=custody.sid)
                .order_by(DigestSubscriptionOccurrence.due_at)
            )
        ).all()
        for slot in slots:
            job = await db.get(Job, slot.job_id)
            batch = await db.get(DigestSubscriptionBatch, slot.batch_id)
            run = await db.get(DigestRun, batch.run_id) if batch.run_id is not None else None
            records.append(
                (
                    native_receipt(slot),
                    (job.id, job.status, job.agent_task_id, job.initiated_by_user_id, job.result),
                    (
                        batch.id,
                        batch.status,
                        batch.period_start,
                        batch.period_end,
                        batch.generation,
                        batch.analysis_ids,
                    ),
                    None if run is None else (run.id, run.status, run.content, run.delivery_state),
                )
            )
    return records


async def test_two_settled_original_windows_restore_only_the_next_legacy_slot(custody, workspace, delivery):
    async with async_session_maker() as db, db.begin():
        # The database, not the test, sets Job.created_at. Put the simulated
        # calendar far enough before that real date to distinguish both clocks.
        actual = (await db.scalar(select(func.clock_timestamp()))).astimezone(UTC)
        first = actual.replace(hour=6, minute=0, second=0, microsecond=0) - timedelta(days=5)
        second = first + timedelta(days=1)
        third = second + timedelta(days=1)
        late_third = third + timedelta(hours=18, minutes=4)
        early = await db.get(AIAnalytics, custody.analysis_id)
        later = await db.get(AIAnalytics, custody.later_id)
        run = await db.get(TaskRun, custody.run_id)
        (await db.get(AgentTask, custody.schedule_id)).next_run_at = first
        run.created_at = early.created_at = first - timedelta(minutes=30)
        later.created_at = first + timedelta(minutes=30)
        only_third = AIAnalytics(
            tenant_id=custody.tenant,
            source_id=early.source_id,
            analysis_fingerprint="first-window-after-two-native-receipts",
            created_at=second + timedelta(minutes=30),
            summary_data={"summary": "Third window only"},
        )
        too_late = AIAnalytics(
            tenant_id=custody.tenant,
            source_id=early.source_id,
            analysis_fingerprint="not-yet-visible-at-restored-due",
            created_at=third + timedelta(minutes=30),
            summary_data={"summary": "Must wait for the following window"},
        )
        db.add_all((only_third, too_late))
        await db.flush()
        third_analysis = only_third.id
        run.result = {
            "artifacts": {
                "analyze": [
                    *run.result["artifacts"]["analyze"],
                    {"kind": "analysis", "id": third_analysis, "source_ids": [early.source_id]},
                    {"kind": "analysis", "id": too_late.id, "source_ids": [early.source_id]},
                ]
            }
        }

    original = await _state(custody)
    with workspace.scope():
        assert await move_digest_custody(custody.sid, expected_due=first, now=first - timedelta(hours=1)) == first
    assert (await _run_explicit_native_window(custody, workspace, first))["status"] == "sent"
    assert (await _run_explicit_native_window(custody, workspace, second))["status"] == "sent"
    history = await _native_history(custody)
    assert [item[0][3] for item in history] == [first, second]
    assert [item[2][-1] for item in history] == [[custody.analysis_id], [custody.later_id]]
    assert delivery.send.await_count == 2
    delivery.summary.assert_not_awaited()

    async with async_session_maker() as db:
        subscription = await db.get(DigestSubscription, custody.sid)
        watermark = (subscription.last_sent_at, subscription.last_analysis_id)

    with workspace.scope():
        assert (
            await move_digest_custody(
                custody.sid, expected_due=third, now=second, reverse=True, expect_two_settled=True
            )
            == third
        )
        restored = await _state(custody)
        assert restored["identity"] == original["identity"]
        assert restored["alias"] == (True, third) and restored["cursor"] == (None, None, None, None)
        assert await _native_history(custody) == history
        async with async_session_maker() as db:
            subscription = await db.get(DigestSubscription, custody.sid)
            assert (subscription.last_sent_at, subscription.last_analysis_id) == watermark

        assert (await tick_tenant(custody.tenant, now=second, tz=ZONE))["enqueued"] == 0
        assert (await tick_tenant(custody.tenant, now=late_third, tz=ZONE))["enqueued"] == 1
        assert (await tick_tenant(custody.tenant, now=late_third, tz=ZONE))["enqueued"] == 0
    async with async_session_maker() as db:
        successor = await db.scalar(select(Job).filter_by(tenant_id=custody.tenant, agent_task_id=custody.schedule_id))
        assert successor is not None and successor.run_at == late_third
        assert third.date() < late_third.date() <= successor.created_at.astimezone(UTC).date()
        observed_creation = successor.created_at
        successor_id = successor.id

    outcome = (await _execute(successor_id, clock=late_third))["result"]
    assert outcome["status"] == "sent"
    async with async_session_maker() as db:
        batch = await db.get(DigestSubscriptionBatch, outcome["batch_id"])
        assert (batch.period_start, batch.period_end, batch.analysis_ids) == (
            third.date(),
            third.date(),
            [third_analysis],
        )
        receipt = await db.get(DigestSubscriptionOccurrence, successor_id)
        assert receipt.due_at == third and receipt.batch_id == batch.id
        assert (await db.get(Job, successor_id)).created_at == observed_creation
    assert (await _native_history(custody))[:2] == history
    with workspace.scope():
        future = (await _state(custody))["alias"][1]
        assert future == third + timedelta(days=1)
        assert (await tick_tenant(custody.tenant, now=future, tz=ZONE))["enqueued"] == 0
        assert (await _state(custody))["alias"] == (True, future)
    assert delivery.send.await_count == 3 and "Third window only" in delivery.send.await_args.args[1]
    assert "Must wait for the following window" not in delivery.send.await_args.args[1]
    delivery.summary.assert_not_awaited()


@pytest.mark.parametrize(
    ("boundary", "code"),
    [
        ("missing", "missing_native_receipt"),
        ("extra", "missing_native_receipt"),
        ("revoked", "payer_denied"),
        ("recipient", "recipient_unavailable"),
    ],
)
async def test_two_window_reversal_holds_incomplete_extra_or_revoked_history(
    custody, workspace, delivery, boundary, code
):
    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
    assert (await _run_explicit_native_window(custody, workspace, LATE))["status"] == "sent"
    now = LATE
    if boundary != "missing":
        assert (await _run_explicit_native_window(custody, workspace, NEXT))["status"] == "sent"
        now = NEXT
    if boundary == "extra":
        now = NEXT + timedelta(days=1)
        assert (await _run_explicit_native_window(custody, workspace, now))["status"] == "skipped"
    if boundary == "revoked":
        async with async_session_maker() as db, db.begin():
            (await db.get(PersonalBillingAccount, custody.account_id)).is_active = False
    if boundary == "recipient":
        async with async_session_maker() as db, db.begin():
            channel = await db.scalar(
                select(TenantChannel).filter_by(tenant_id=custody.tenant, is_active=True, is_digest_target=True)
            )
            assert channel is not None
            channel.is_digest_target = False

    state, history = await _state(custody), await _native_history(custody)
    delivered = delivery.send.await_count
    with workspace.scope(), pytest.raises(PermissionError, match=code):
        await move_digest_custody(
            custody.sid, expected_due=state["cursor"][1], now=now, reverse=True, expect_two_settled=True
        )
    assert await _state(custody) == state
    assert await _native_history(custody) == history
    assert delivery.send.await_count == delivered


async def _manual_stage(custody, workspace):
    from app.services.digest.manual_subscriptions import admit_manual_due_subscription

    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
        return await admit_manual_due_subscription(custody.sid, expected_due=DUE, now=LATE)


async def test_already_due_manual_and_scheduled_tick_share_one_delivery(custody, workspace, delivery):
    from app.models.notifications.digest_subscription import DigestManualIntent
    from app.services.digest.manual_subscriptions import admit_manual_due_subscription

    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
        staged = await _state(custody)
        with pytest.raises(PermissionError, match="exact_due_required"):
            await admit_manual_due_subscription(custody.sid, expected_due=DUE, now=BEFORE)
        job_id, repeated = await asyncio.gather(
            admit_manual_due_subscription(custody.sid, expected_due=DUE, now=LATE),
            admit_manual_due_subscription(custody.sid, expected_due=DUE, now=LATE),
        )
        assert job_id == repeated
        assert await _state(custody) == staged
        with pytest.raises(PermissionError, match="requires_review"):
            await admit_due_subscription(custody.sid, DUE, now=LATE)
        blocked = await tick_tenant(custody.tenant, now=LATE, tz=ZONE, isolated_digest_subscription_id=custody.sid)
        assert blocked == {"due": 1, "enqueued": 0, "failed": 1}
        assert await _state(custody) == staged
    async with async_session_maker() as db:
        job = await db.get(Job, job_id)
        intent = await db.get(DigestManualIntent, job_id)
        assert job.initiated_by_user_id == intent.actor_id == intent.payer_user_id == workspace.user.id
        assert job.agent_task_id is None and job.task_run_id is None and job.max_attempts == 1 and job.payload == {}
        assert intent.due_at == DUE and intent.payer_consent_id > 0 and intent.payer_consent_version == 1
        assert intent.payer_account_id == custody.account_id and intent.batch_id is None

    result = (await _execute(job_id, clock=LATE))["result"]
    assert result["status"] == "sent" and await _state(custody) == staged
    delivery.send.assert_awaited_once()
    delivery.summary.assert_not_awaited()
    async with async_session_maker() as db:
        batch = await db.get(DigestSubscriptionBatch, result["batch_id"])
        manual_run = await db.get(DigestRun, batch.run_id)
        checkpoint = manual_run.delivery_state
        assert (batch.period_start, batch.period_end, batch.analysis_ids) == (
            DUE.date(),
            DUE.date(),
            [custody.analysis_id],
        )
        assert manual_run.llm_cost is None and (await db.get(Job, job_id)).llm_cost is None

    with workspace.scope():
        assert await admit_manual_due_subscription(custody.sid, expected_due=DUE, now=LATE) == job_id
        tick = await tick_tenant(custody.tenant, now=LATE, tz=ZONE, isolated_digest_subscription_id=custody.sid)
        assert tick == {"due": 1, "enqueued": 1, "failed": 0}
        admitted = (await _state(custody))["cursor"]
        scheduled_id = admitted[-1]
        assert admitted[1] == NEXT and scheduled_id not in (None, job_id)
        with pytest.raises(PermissionError, match="exact_due_required"):
            await admit_manual_due_subscription(custody.sid, expected_due=DUE, now=LATE)
        with pytest.raises(PermissionError, match="requires_drain"):
            await move_digest_custody(custody.sid, expected_due=NEXT, now=LATE, reverse=True)
        assert (await _state(custody))["cursor"] == admitted

    assert (await _execute(scheduled_id, clock=LATE))["result"] == {"status": "sent", "batch_id": result["batch_id"]}
    async with async_session_maker() as db:
        scheduled_job = await db.get(Job, scheduled_id)
        recurring = await db.get(DigestSubscriptionOccurrence, scheduled_id)
        manual = await db.get(DigestManualIntent, job_id)
        run = await db.get(DigestRun, manual_run.id)
        assert scheduled_job.initiated_by_user_id is None and scheduled_job.agent_task_id is None
        assert recurring.due_at == manual.due_at == DUE and recurring.batch_id == manual.batch_id == result["batch_id"]
        assert run.delivery_state == checkpoint
    delivery.send.assert_awaited_once()
    delivery.summary.assert_not_awaited()
    async with async_session_maker() as db, db.begin():
        (await db.get(PersonalBillingAccount, custody.account_id)).is_active = False
    with workspace.scope(), pytest.raises(PermissionError, match="payer_denied"):
        await move_digest_custody(custody.sid, expected_due=NEXT, now=LATE, reverse=True)
    assert (await _state(custody))["cursor"] == admitted
    async with async_session_maker() as db, db.begin():
        (await db.get(PersonalBillingAccount, custody.account_id)).is_active = True

    with workspace.scope():
        assert await move_digest_custody(custody.sid, expected_due=NEXT, now=LATE, reverse=True) == NEXT
        restored = await _state(custody)
        assert restored["alias"] == (True, NEXT) and restored["cursor"] == (None, None, None, None)
        assert await _legacy_tick(custody, DUE) is None
        legacy = await _legacy_tick(custody, NEXT)
        assert legacy and legacy["job"].agent_task_id == custody.schedule_id
        assert await _legacy_tick(custody, NEXT) is None

    next_result = (await _execute(legacy["job"].id, clock=NEXT))["result"]
    assert next_result["status"] == "sent" and next_result["batch_id"] != result["batch_id"]
    async with async_session_maker() as db:
        next_batch = await db.get(DigestSubscriptionBatch, next_result["batch_id"])
        assert (next_batch.period_start, next_batch.period_end, next_batch.analysis_ids) == (
            NEXT.date(),
            NEXT.date(),
            [custody.later_id],
        )
        manual = await db.get(DigestManualIntent, job_id)
        assert manual.batch_id == result["batch_id"] and manual.due_at == DUE
        recurring = await db.get(DigestSubscriptionOccurrence, scheduled_id)
        assert recurring.batch_id == manual.batch_id and recurring.due_at == manual.due_at
        assert (await db.get(DigestRun, manual_run.id)).delivery_state == checkpoint
    assert delivery.send.await_count == 2
    delivery.summary.assert_not_awaited()


async def test_existing_scheduled_admission_is_not_replaced_by_manual(custody, workspace, delivery):
    from app.models.notifications.digest_subscription import DigestManualIntent
    from app.services.digest.manual_subscriptions import admit_manual_due_subscription

    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
        assert (await tick_tenant(custody.tenant, now=LATE, tz=ZONE, isolated_digest_subscription_id=custody.sid))[
            "enqueued"
        ] == 1
        scheduled = (await _state(custody))["cursor"][-1]
        with pytest.raises(PermissionError, match="exact_due_required"):
            await admit_manual_due_subscription(custody.sid, expected_due=DUE, now=LATE)
    assert (await _execute(scheduled, clock=LATE))["result"]["status"] == "sent"
    async with async_session_maker() as db:
        assert await db.scalar(select(DigestManualIntent.job_id).filter_by(tenant_id=custody.tenant)) is None
    delivery.send.assert_awaited_once()


@pytest.mark.parametrize("revoked", ["actor", "payer"])
async def test_queued_due_manual_stops_when_its_actor_or_payer_is_revoked(
    custody, workspace, delivery, revoked, monkeypatch
):
    from app.services.digest import job_delivery
    from app.services.digest.manual_subscriptions import admit_manual_due_subscription

    job_id = await _manual_stage(custody, workspace)
    staged = await _state(custody)
    revoked_at_delivery = []
    if revoked == "actor":
        async with async_session_maker() as db, db.begin():
            (await db.get(User, workspace.user.id)).is_active = False
    else:
        publish = job_delivery.publish_checkpoint

        async def revoke_after_reservation(run_id, generation, alive):
            async with async_session_maker() as db, db.begin():
                (await db.get(PersonalBillingAccount, custody.account_id)).is_active = False
            revoked_at_delivery.append(run_id)
            return await publish(run_id, generation, alive)

        monkeypatch.setattr(job_delivery, "publish_checkpoint", revoke_after_reservation)
    await _execute(job_id, clock=LATE)
    assert bool(revoked_at_delivery) is (revoked == "payer")
    delivery.send.assert_not_awaited()
    delivery.summary.assert_not_awaited()
    with workspace.scope():
        with pytest.raises(PermissionError):
            await admit_manual_due_subscription(custody.sid, expected_due=DUE, now=LATE)
        assert (await tick_tenant(custody.tenant, now=LATE, tz=ZONE, isolated_digest_subscription_id=custody.sid))[
            "enqueued"
        ] == 0
    assert await _state(custody) == staged
    async with async_session_maker() as db:
        batch = await db.scalar(select(DigestSubscriptionBatch).filter_by(subscription_id=custody.sid))
        if revoked == "actor":
            assert batch is None
        else:
            assert batch is not None and batch.status != "sent"


async def test_unknown_due_manual_is_not_replayed_or_adopted(custody, workspace, delivery):
    from app.models.notifications.digest_subscription import DigestManualIntent
    from app.services.digest.manual_subscriptions import admit_manual_due_subscription

    delivery.send.return_value = {"outcome": "uncertain"}
    job_id = await _manual_stage(custody, workspace)
    staged = await _state(custody)
    await _execute(job_id, clock=LATE)
    with workspace.scope():
        with pytest.raises(PermissionError):
            await admit_manual_due_subscription(custody.sid, expected_due=DUE, now=LATE)
        assert (await tick_tenant(custody.tenant, now=LATE, tz=ZONE, isolated_digest_subscription_id=custody.sid))[
            "enqueued"
        ] == 0
    assert await _state(custody) == staged
    async with async_session_maker() as db:
        intent = await db.get(DigestManualIntent, job_id)
        batch = await db.get(DigestSubscriptionBatch, intent.batch_id)
        run = await db.get(DigestRun, batch.run_id)
        assert batch.status == "failed" and run.delivery_state["targets"][0]["parts"][0]["status"] == "uncertain"
        assert await db.scalar(select(DigestSubscriptionOccurrence.job_id).filter_by(tenant_id=custody.tenant)) is None
    delivery.send.assert_awaited_once()
    delivery.summary.assert_not_awaited()


async def test_manual_intent_populated_downgrade_refuses_before_ddl(custody, workspace, delivery):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from app.models.notifications.digest_subscription import DigestManualIntent

    job_id = await _manual_stage(custody, workspace)
    revision = import_module("migrations.versions.p22t98_manual_digest")

    def refused(connection):
        with Operations.context(MigrationContext.configure(connection)):
            with pytest.raises(RuntimeError, match="Manual digest evidence requires separately reviewed retention"):
                revision.downgrade()

    async with async_session_maker() as db, db.begin():
        connection = await db.connection()
        await connection.run_sync(refused)
        intent = await db.get(DigestManualIntent, job_id)
        assert (intent.job_id, intent.actor_id, intent.due_at, intent.batch_id) == (
            job_id,
            workspace.user.id,
            DUE,
            None,
        )
    delivery.send.assert_not_awaited()


async def test_first_restored_slot_holds_without_matching_evidence(custody, workspace, delivery, monkeypatch):
    from app.services.digest.restored_subscriptions import MARKER

    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
    assert (await _run_explicit_native_window(custody, workspace, DUE))["status"] == "sent"
    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=NEXT, now=DUE, reverse=True)
    original = await _state(custody)
    async with async_session_maker() as db:
        marker = (await db.get(AgentTask, custody.schedule_id)).payload
    assert MARKER in marker
    for payload in ({}, {MARKER: {**marker[MARKER], "signature": "0" * 32}}, marker):
        async with async_session_maker() as db, db.begin():
            (await db.get(AgentTask, custody.schedule_id)).payload = payload
        clock = NEXT if payload != marker else NEXT + timedelta(days=1)
        with workspace.scope():
            assert (await tick_tenant(custody.tenant, now=clock, tz=ZONE))["enqueued"] == 0
        assert await _state(custody) == original

    monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", False)
    with workspace.scope():
        assert (await tick_tenant(custody.tenant, now=NEXT, tz=ZONE))["enqueued"] == 0
    assert await _state(custody) == original
    monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", True)

    async with async_session_maker() as db, db.begin():
        predecessor = await db.scalar(
            select(DigestSubscriptionOccurrence).filter_by(tenant_id=custody.tenant, subscription_id=custody.sid)
        )
        await db.delete(predecessor)
    with workspace.scope():
        assert (await tick_tenant(custody.tenant, now=NEXT, tz=ZONE))["enqueued"] == 0
    assert await _state(custody) == original
    async with async_session_maker() as db:
        assert (
            await db.scalar(select(Job.id).filter_by(tenant_id=custody.tenant, agent_task_id=custody.schedule_id))
            is None
        )
    delivery.send.assert_awaited_once()
    delivery.summary.assert_not_awaited()


async def test_restored_dispatch_does_not_fall_back_after_marker_is_lost(custody, workspace, delivery):
    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
    assert (await _run_explicit_native_window(custody, workspace, DUE))["status"] == "sent"
    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=NEXT, now=DUE, reverse=True)
        inherited = await _legacy_tick(custody, NEXT)
    assert inherited is not None
    restored_job_id = inherited["job"].id
    async with async_session_maker() as db, db.begin():
        (await db.get(AgentTask, custody.schedule_id)).payload = {}
    job = await JobManager.claim_job(restored_job_id, now=NEXT)
    assert job is not None
    outcome = await _execute_claimed(job, allow_retry=False)
    assert outcome["status"] == "failed"
    async with async_session_maker() as db:
        row = await db.get(DigestSubscriptionOccurrence, restored_job_id)
        assert row.due_at == NEXT and row.batch_id is None
        batches = list(
            await db.scalars(
                select(DigestSubscriptionBatch).filter_by(tenant_id=custody.tenant, subscription_id=custody.sid)
            )
        )
        assert [batch.period_start for batch in batches] == [DUE.date()]
    delivery.send.assert_awaited_once()
    delivery.summary.assert_not_awaited()


async def test_settled_manual_reversal_holds_after_terminal_job_history_pruning(custody, workspace, delivery):
    from app.jobs.lifecycle import cleanup_terminal_job_history, retention_cutoff
    from app.models.notifications.digest_subscription import DigestManualIntent
    from app.services.digest.manual_subscriptions import admit_manual_due_subscription

    manual_job_id = await _manual_stage(custody, workspace)
    result = (await _execute(manual_job_id, clock=LATE))["result"]
    assert result["status"] == "sent"
    with workspace.scope():
        tick = await tick_tenant(custody.tenant, now=LATE, tz=ZONE, isolated_digest_subscription_id=custody.sid)
        assert tick == {"due": 1, "enqueued": 1, "failed": 0}
    original = await _state(custody)
    scheduled_job_id = original["cursor"][-1]
    assert original["cursor"][1] == NEXT and scheduled_job_id not in (None, manual_job_id)
    assert (await _execute(scheduled_job_id, clock=LATE))["result"] == {
        "status": "sent",
        "batch_id": result["batch_id"],
    }
    original_history = await _frozen_delivery(custody)
    cutoff_clock = datetime.now(UTC)
    done_cutoff = retention_cutoff(cutoff_clock, "done", None)
    async with async_session_maker() as db, db.begin():
        job = await db.get(Job, manual_job_id)
        adoption = await db.get(Job, scheduled_job_id)
        intent = await db.get(DigestManualIntent, manual_job_id)
        assert job.status == adoption.status == "done"
        assert job.initiated_by_user_id == intent.actor_id == workspace.user.id
        assert adoption.initiated_by_user_id is None and adoption.finished_at >= done_cutoff
        assert intent.batch_id == result["batch_id"]
        # Set only the synthetic manual Job's age across the actual lifecycle
        # cutoff; the normal scoped retention implementation does the pruning.
        job.finished_at = done_cutoff - timedelta(seconds=1)

    with workspace.scope():
        assert await cleanup_terminal_job_history(tenant_id=custody.tenant, now=cutoff_clock) >= 1
        with pytest.raises(PermissionError, match="manual_history_requires_review"):
            await move_digest_custody(custody.sid, expected_due=NEXT, now=LATE, reverse=True)
        with pytest.raises(PermissionError, match="exact_due_required"):
            await admit_manual_due_subscription(custody.sid, expected_due=DUE, now=LATE)
        assert await _legacy_tick(custody, NEXT) is None
    assert await _state(custody) == original
    assert await _frozen_delivery(custody) == original_history
    async with async_session_maker() as db:
        assert await db.get(Job, manual_job_id) is None
        assert (await db.get(Job, scheduled_job_id)).status == "done"
        intent = await db.get(DigestManualIntent, manual_job_id)
        assert (intent.tenant_id, intent.subscription_id, intent.due_at, intent.batch_id) == (
            custody.tenant,
            custody.sid,
            DUE,
            result["batch_id"],
        )
    delivery.send.assert_awaited_once()
    delivery.summary.assert_not_awaited()
