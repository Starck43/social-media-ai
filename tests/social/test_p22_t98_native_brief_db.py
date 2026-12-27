"""Real native Job admission/worker and D18 inbox on the private PostgreSQL test lane."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select

from app.core.config import settings
from app.core.database import async_engine, async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _execute_claimed
from app.models import (
    Job,
    MorningBriefOccurrence,
    Notification,
    NotificationDelivery,
    NotificationReceipt,
    TenantUser,
)
from app.models.managers.job_manager import JobManager
from app.services.notifications.inbox import PersonalInbox
from app.services.notifications.messenger import messenger_service
from app.services.social.brief_history import delivered_window
from app.services.social.brief_schedule import idempotency_key
from app.services.social.native_brief_intent import NATIVE_EVENT, verify_intent
from app.services.social.native_morning_brief import JOB_TYPE, admit_due, save_settings
from app.types import NotificationType
from scripts.rehearse_task_fence import _check_target
from tests.shared.fixtures.personal_workspace import personal_world as personal_world
from tests.shared.legacy_delivery import configure_schedule
from tests.shared.legacy_schedules import AgentTask
from tests.social.test_p20_t02_schedule_db import owner_scope

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
UTC = timezone.utc
DUE = datetime(2025, 12, 14, 6, tzinfo=UTC)
LATE = datetime(2025, 12, 15, 0, 3, tzinfo=UTC)


@pytest.fixture(scope="module", autouse=True)
async def isolated_target():
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("private t12_drill required")
    async with async_session_maker() as db:
        await _check_target(db)


@pytest.fixture(autouse=True)
def historical_delivery(isolated_target, monkeypatch):
    monkeypatch.setattr("app.tasks.schedule_storage.PAUSED_DELIVERY_JOBS", frozenset())


async def _save(world, *, revision=0, enabled=True):
    with owner_scope(world):
        return await save_settings(
            user_id=world.users[0].id,
            expected_revision=revision,
            enabled=enabled,
            inbox_consent=enabled,
            local_time="09:00",
            timezone_name="Europe/Kirov",
            days=2,
            now=DUE - timedelta(hours=1),
        )


@pytest.fixture
async def case(personal_world, monkeypatch):
    monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", True)
    send = AsyncMock(side_effect=AssertionError("no external transport from a native inbox brief"))
    monkeypatch.setattr(messenger_service, "send_notification", send)
    row = await _save(personal_world)
    assert row.revision == 1 and row.next_due_at == DUE
    yield personal_world, row
    send.assert_not_awaited()


async def _execute(job_id, now=LATE):
    claim = await JobManager.claim_job(job_id, now=now)
    assert claim is not None and claim.agent_task_id is None
    return await _execute_claimed(claim)


async def _slot(job_id):
    async with async_session_maker() as db:
        return await db.scalar(select(MorningBriefOccurrence).filter_by(job_id=job_id))


async def test_two_admissions_delayed_window_and_immutable_inbox_receipt(case, monkeypatch):
    world, row = case
    tenant, user = row.tenant_id, row.user_id
    with tenant_scope(tenant):
        async with async_session_maker() as db:
            assert await db.scalar(select(Job.id).filter_by(tenant_id=tenant, job_type=JOB_TYPE)) is None
        left, right = await asyncio.gather(admit_due(row.id, DUE, now=LATE), admit_due(row.id, DUE, now=LATE))
        assert (left is None) != (right is None)
        job_id = left or right
        stored = await _slot(job_id)
        assert stored.local_date == DUE.date() and stored.due_at == DUE
        result = await _execute(job_id)
        assert result["result"]["status"] == "queued"
        notification_id = result["result"]["notification_id"]
        assert (await _slot(job_id)).notification_id == notification_id
        async with async_session_maker() as db, db.begin():
            job = await db.get(Job, job_id)
            assert job.payload == {} and job.run_at == LATE
            assert await db.scalar(select(AgentTask.id).filter_by(tenant_id=tenant, job_type="social.brief")) is None
            assert await db.scalar(select(NotificationDelivery.id).filter_by(tenant_id=tenant)) is None
            job.status = "pending"  # Fixture-only repeat of a fully settled claim.
        again = await _execute(job_id)
        assert again["result"] == {"status": "skipped", "reason": "native_brief_already_published"}
        async with async_session_maker() as db:
            events = (
                await db.scalars(select(Notification).filter_by(tenant_id=tenant, related_entity_type=NATIVE_EVENT))
            ).all()
            assert [event.id for event in events] == [notification_id]
    with owner_scope(world):
        opened = await delivered_window(tenant, user, notification_id=notification_id)
        assert opened.origin == (NATIVE_EVENT, stored.id)
        assert (opened.start, opened.end) == (date(2025, 12, 13), date(2025, 12, 14))
        assert (await delivered_window(tenant, user, token=stored.intent_token)) == opened
        assert (await PersonalInbox(world.users[0]).destination(events[0])).startswith("/digests/morning?")
    revoked = await _save(world, revision=1, enabled=False)
    assert revoked.revision == 2 and revoked.next_due_at is None
    monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", False)
    with owner_scope(world):
        assert await delivered_window(tenant, user, notification_id=notification_id) == opened
        with pytest.raises(ValueError, match="native_owner_present"):
            await configure_schedule(
                tenant, user, local_time="09:00", timezone_name="Europe/Kirov", days=2, channel="inbox"
            )


@pytest.mark.parametrize("change", ["revision", "membership", "signature", "flag"])
async def test_native_claim_cannot_publish_after_revocation_or_drift(case, monkeypatch, change):
    world, row = case
    with tenant_scope(row.tenant_id):
        job_id = await admit_due(row.id, DUE, now=LATE)
        assert job_id is not None
        if change == "revision":
            await _save(world, revision=1, enabled=False)
        elif change == "flag":
            monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", False)
        else:
            async with async_session_maker() as db, db.begin():
                if change == "membership":
                    member = await db.scalar(
                        select(TenantUser).filter_by(tenant_id=row.tenant_id, user_id=row.user_id, channel="web")
                    )
                    member.is_active = False
                else:
                    slot = await db.scalar(select(MorningBriefOccurrence).filter_by(job_id=job_id))
                    slot.intent_token += "changed"
        await _execute(job_id)
        assert (await _slot(job_id)).notification_id is None
        async with async_session_maker() as db:
            assert (
                await db.scalar(
                    select(Notification.id).filter_by(tenant_id=row.tenant_id, related_entity_type=NATIVE_EVENT)
                )
                is None
            )


async def test_no_payload_grant_and_no_replay_of_old_unknown_window(case):
    world, row = case
    with owner_scope(world):
        with pytest.raises(PermissionError, match="revision_changed"):
            await _save(world, revision=0)
        job_id = await admit_due(row.id, DUE, now=LATE)
        slot = await _slot(job_id)
        intent = verify_intent(slot.intent_token, tenant_id=row.tenant_id, user_id=row.user_id)
        forged = await JobManager().enqueue(
            JOB_TYPE, payload={"intent_token": slot.intent_token, "occurrence_id": slot.id}, run_at=LATE
        )
        assert (await _execute(forged.id))["status"] == "failed"
        start, end = intent.window
        async with async_session_maker() as db, db.begin():
            prior = await NotificationReceipt.objects.publish(
                session=db,
                recipient_user_ids=[row.user_id],
                title="Retained legacy event",
                message="Old signed transport evidence",
                notification_type=NotificationType.SYSTEM_UPDATE,
                related_entity_type="social_morning_brief",
                related_entity_id=123,
                dedup_key=idempotency_key(intent.schedule, start=start, end=end),
            )
            db.add(
                NotificationDelivery(
                    tenant_id=row.tenant_id,
                    notification_id=prior.id,
                    user_id=row.user_id,
                    channel="telegram",
                    state="unknown",
                    next_attempt_at=LATE,
                )
            )
        outcome = await _execute(job_id)
        assert outcome["result"] == {"status": "skipped", "reason": "native_brief_window_already_exists"}
        assert (await _slot(job_id)).notification_id is None
        async with async_session_maker() as db:
            retained = await db.scalar(select(NotificationDelivery).filter_by(notification_id=prior.id))
            assert retained.state == "unknown" and (await db.get(Notification, prior.id)).message == prior.message
        with pytest.raises(PermissionError, match="occurrence_unsettled"):
            await admit_due(row.id, DUE + timedelta(days=1), now=DUE + timedelta(days=1))


async def test_legacy_owner_blocks_native_settings(personal_world, monkeypatch):
    monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", True)
    tenant = personal_world.tenants[0].id
    user = personal_world.users[0]
    with owner_scope(personal_world):
        legacy = await configure_schedule(
            tenant,
            user.id,
            local_time="09:00",
            timezone_name="Europe/Kirov",
            days=2,
            channel="inbox",
        )
        with pytest.raises(PermissionError, match="legacy_owner_present"):
            await _save(personal_world)
    async with async_session_maker() as db:
        unchanged = await db.get(AgentTask, legacy.id)
        assert unchanged.is_active and unchanged.payload == legacy.payload


async def test_populated_downgrade_does_not_drop_settings_or_occurrence(case):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = import_module("tests.fixtures.historical.versions.0180_p22t98_brief_settings")

    _, row = case
    with tenant_scope(row.tenant_id):
        job_id = await admit_due(row.id, DUE, now=LATE)

    def refused(connection):
        with Operations.context(MigrationContext.configure(connection)):
            with pytest.raises(RuntimeError, match="separately verified reversal"):
                migration.downgrade()

    async with async_session_maker() as db, db.begin():
        connection = await db.connection()
        await connection.run_sync(refused)
        assert await db.scalar(select(MorningBriefOccurrence.id).filter_by(job_id=job_id)) is not None


@pytest.fixture
def account_lock_trace():
    locks = []
    schema = settings.DB_SCHEMA

    def capture(connection, cursor, statement, parameters, context, executemany):
        sql = " ".join(statement.upper().split())
        for table in ("users", "tenants"):
            if f"FROM {schema.upper()}.{table.upper()} " in sql and " FOR " in sql:
                locks.append((table, parameters[0], sql.split(" FOR ", 1)[1]))

    event.listen(async_engine.sync_engine, "before_cursor_execute", capture)
    try:
        yield locks
    finally:
        event.remove(async_engine.sync_engine, "before_cursor_execute", capture)


@pytest.mark.parametrize("plans,user_index", [(True, 1), (True, 0), (False, 1)])
async def test_native_paths_use_account_and_workspace_order(
    personal_world, monkeypatch, account_lock_trace, plans, user_index
):
    world = personal_world
    tenant = world.tenants[0]
    user_id = world.users[user_index].id
    payer_id = tenant.plan_holder_user_id
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", plans)
    monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", True)

    if plans:
        from app.models import Tenant
        from app.models.tenancy.service_plan import ServicePlanPolicy, UserServicePlan
        from app.services.tenancy import service_plan_policy

        load_policy = service_plan_policy.load_workspace_policy

        async def with_account_plan(db, tenant_id):
            # Keep the immutable fixture policy inside this lookup. The
            # account and workspace locks are already held by the caller.
            assert tenant_id == tenant.id
            async with db.begin_nested() as seed:
                db.add(
                    ServicePlanPolicy(
                        plan_code="starter",
                        policy_version=101,
                        module_grants=["*"],
                        daily_quotas={},
                        resource_limits=Tenant.PLAN_LIMITS["starter"],
                    )
                )
                await db.flush()
                db.add(UserServicePlan(user_id=payer_id, plan_code="starter", policy_version=101))
                await db.flush()
                context = await load_policy(db, tenant_id)
                await seed.rollback()
                return context

        monkeypatch.setattr(service_plan_policy, "load_workspace_policy", with_account_plan)

    def assert_order():
        tenant_lock = ("tenants", tenant.id, "NO KEY UPDATE")
        if plans:
            # The repeated holder UPDATE is the original admission check; it
            # must not acquire the holder for the first time or upgrade SHARE.
            expected = [
                ("users", uid, "UPDATE" if uid == payer_id else "SHARE") for uid in sorted({payer_id, user_id})
            ] + [("users", payer_id, "UPDATE"), tenant_lock]
        else:
            expected = [tenant_lock, ("users", user_id, "SHARE")]
        assert account_lock_trace[: len(expected)] == expected
        assert len([row for row in account_lock_trace if row[0] == "users"]) == len(
            [row for row in expected if row[0] == "users"]
        )
        account_lock_trace.clear()

    with owner_scope(world, user_index=user_index):
        row = await save_settings(
            user_id=user_id,
            expected_revision=0,
            enabled=True,
            inbox_consent=True,
            local_time="09:00",
            timezone_name="Europe/Kirov",
            days=2,
            now=DUE - timedelta(hours=1),
        )
        assert_order()
        job_id = await admit_due(row.id, DUE, now=LATE)
        assert_order()
        dispatched = await _execute(job_id)
        assert dispatched["result"]["status"] == "queued"
        assert_order()


async def test_stale_expected_holder_refuses_before_any_new_user_lock(personal_world, monkeypatch, account_lock_trace):
    from app.core.tenant_context import TenantContextError

    tenant = personal_world.tenants[0]
    wrong_holder = personal_world.users[1].id
    assert wrong_holder != tenant.plan_holder_user_id
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", True)
    with tenant_scope(tenant.id):
        async with async_session_maker() as db, db.begin():
            with pytest.raises(TenantContextError, match="plan holder changed"):
                await JobManager.lock_source_admission(db, tenant.id, expected_plan_holder_id=wrong_holder)
    assert account_lock_trace == []
