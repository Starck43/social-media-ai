"""Ordinary-shaped private PostgreSQL; only external digest effects are doubles."""

from datetime import timedelta

import pytest
from sqlalchemy import func, select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import AIAnalytics, DigestSubscription, Job, Tenant
from app.models.billing.billing import PersonalBillingAccount
from app.models.planner import TaskRun
from app.services.digest import protected_handoff as handoff
from app.services.digest.native_subscriptions import admit_due_subscription
from tests.jobs.test_p22_t55_digest_subscriptions_db import delivery as delivery
from tests.jobs.test_p22_t55_digest_subscriptions_db import expire_owned_admission_audit as expire_owned_admission_audit
from tests.jobs.test_p22_t55_digest_subscriptions_db import prepare
from tests.jobs.test_p22_t98_digest_custody_db import UTC, ZONE, _execute, _native_history
from tests.shared.legacy_enqueue import tick_tenant
from tests.shared.legacy_schedules import AgentTask
from tests.shared.payer_cleanup import purge_task_payer_consents

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def protected(workspace, vk_sources, delivery, monkeypatch):
    async with async_session_maker() as db:
        assert settings.DB_SCHEMA == "t98_protected_drill"
        assert await db.scalar(text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''"))
        actual = (await db.scalar(select(func.clock_timestamp()))).astimezone(UTC)
    monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", True)
    monkeypatch.setattr(settings, "DIGEST_PROTECTED_HANDOFF_ENABLED", True)
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    case = await prepare(workspace, vk_sources)
    case.tenant = workspace.tenants[0].id
    case.due = actual.replace(hour=6, minute=0, second=0, microsecond=0) - timedelta(days=5)
    case.before = case.due - timedelta(hours=1)
    async with async_session_maker() as db, db.begin():
        (await db.get(Tenant, case.tenant)).timezone = ZONE
        (await db.get(AgentTask, case.schedule_id)).next_run_at = case.due
        run = await db.get(TaskRun, case.run_id)
        first = await db.get(AIAnalytics, case.analysis_id)
        run.created_at = first.created_at = case.due - timedelta(minutes=30)
        other = [
            AIAnalytics(
                tenant_id=case.tenant,
                source_id=first.source_id,
                analysis_fingerprint=f"protected-digest-window-{offset}",
                created_at=case.due + timedelta(days=offset, minutes=30),
                summary_data={"summary": f"Protected fixture window {offset}"},
            )
            for offset in range(3)
        ]
        db.add_all(other)
        await db.flush()
        case.later = [item.id for item in other]
        run.result = {
            "artifacts": {
                "analyze": [
                    *run.result["artifacts"]["analyze"],
                    *({"kind": "analysis", "id": item.id, "source_ids": [first.source_id]} for item in other),
                ],
            }
        }
    with workspace.scope():
        account = await PersonalBillingAccount.objects.configure_self("1.00")
        account_id = case.account_id = account.id
        await PersonalBillingAccount.objects.consent_task_payer(case.schedule_id)
    try:
        yield case
    finally:
        await purge_task_payer_consents(case.tenant)
        async with async_session_maker() as db, db.begin():
            await db.delete(await db.get(PersonalBillingAccount, account_id))


async def _stage(protected, workspace):
    with workspace.scope():
        review = await handoff.review(protected.sid, now=protected.before)
        generation = await handoff.confirm(protected.sid, confirmation=review["confirmation"], now=protected.before)
        await handoff.transfer(protected.sid, generation=generation, now=protected.before)
    return generation


async def _due_job(tenant):
    async with async_session_maker() as db:
        return await db.scalar(
            select(Job.id).filter_by(tenant_id=tenant, status="pending", job_type="digest.subscription")
        )


async def test_one_confirmed_digest_resumes_after_new_sessions_and_reverses_at_original_due(
    protected, workspace, delivery
):
    generation = await _stage(protected, workspace)
    first = protected.due
    second, third = first + timedelta(days=1), first + timedelta(days=2)
    for instant in (first, second):
        # No interactive context or stored application object crosses this
        # producer/claimer/worker cycle. Each opens an ordinary new session.
        with tenant_scope(protected.tenant):
            assert (await tick_tenant(protected.tenant, now=instant, tz=ZONE))["enqueued"] == 0
            assert (
                await tick_tenant(
                    protected.tenant, now=instant, tz=ZONE, protected_digest_subscription_id=protected.sid
                )
            )["enqueued"] == 1
            jid = await _due_job(protected.tenant)
            if instant == first:
                pending = await tick_tenant(
                    protected.tenant, now=second, tz=ZONE, protected_digest_subscription_id=protected.sid
                )
                assert pending["enqueued"] == 0 and pending["failed"] == 1
            assert (
                await tick_tenant(
                    protected.tenant, now=instant, tz=ZONE, protected_digest_subscription_id=protected.sid
                )
            )["enqueued"] == 0
        assert (await _execute(jid, clock=instant))["result"]["status"] == "sent"
    history = await _native_history(protected)
    assert [row[0][3] for row in history] == [first, second]
    assert delivery.send.await_count == 2

    with workspace.scope():
        assert await handoff.reverse(protected.sid, generation=generation, now=second) == third
    assert await _native_history(protected) == history
    late = third + timedelta(hours=18, minutes=4)
    with tenant_scope(protected.tenant):
        assert (await tick_tenant(protected.tenant, now=late, tz=ZONE))["enqueued"] == 1
        jid = await _due_job(protected.tenant)
        assert (await tick_tenant(protected.tenant, now=late, tz=ZONE))["enqueued"] == 0
    async with async_session_maker() as db:
        job = await db.get(Job, jid)
        assert job.agent_task_id == protected.schedule_id
        assert job.created_at.astimezone(UTC).date() >= late.date() > third.date()
    assert (await _execute(jid, clock=late))["result"]["status"] == "sent"
    history_now = await _native_history(protected)
    assert history_now[:2] == history
    assert history_now[2][0][3] == third
    assert history_now[2][2][-1] == [protected.later[1]]
    assert delivery.send.await_count == 3
    delivery.summary.assert_not_awaited()


async def test_nomination_is_not_confirmation_and_revoke_holds_admission(protected, workspace, delivery):
    with tenant_scope(protected.tenant):
        assert (
            await tick_tenant(
                protected.tenant, now=protected.before, tz=ZONE, protected_digest_subscription_id=protected.sid
            )
        )["enqueued"] == 0
    await _stage(protected, workspace)
    with workspace.scope(), pytest.raises(PermissionError):
        await admit_due_subscription(protected.sid, protected.due, now=protected.due)
    async with async_session_maker() as db, db.begin():
        (await db.get(PersonalBillingAccount, protected.account_id)).is_active = False
    with tenant_scope(protected.tenant):
        result = await tick_tenant(
            protected.tenant, now=protected.due, tz=ZONE, protected_digest_subscription_id=protected.sid
        )
    assert result["failed"] == 1 and result["enqueued"] == 0
    async with async_session_maker() as db:
        sub = await db.get(DigestSubscription, protected.sid)
        assert sub.native_due_at == protected.due and sub.native_last_job_id is None
    delivery.send.assert_not_awaited()


async def test_already_queued_protected_job_does_not_publish_after_consent_loses_eligible_payer(
    protected, workspace, delivery
):
    await _stage(protected, workspace)
    with tenant_scope(protected.tenant):
        stats = await tick_tenant(
            protected.tenant, now=protected.due, tz=ZONE, protected_digest_subscription_id=protected.sid
        )
        assert stats["enqueued"] == 1
        jid = await _due_job(protected.tenant)
    async with async_session_maker() as db, db.begin():
        (await db.get(PersonalBillingAccount, protected.account_id)).is_active = False
    await _execute(jid, clock=protected.due)
    async with async_session_maker() as db:
        sub = await db.get(DigestSubscription, protected.sid)
        assert sub.native_last_job_id == jid and sub.last_sent_at is None
    delivery.send.assert_not_awaited()
    delivery.summary.assert_not_awaited()
