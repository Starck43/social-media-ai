"""Protected Inbox custody on a disposable normal-shaped schema, not t12_drill."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import JobClaim
from app.jobs.handlers import HANDLERS
from app.jobs.progress import ProgressSession, bind, unbind
from app.models import (
    ActionAuditEvent,
    Job,
    MorningBriefOccurrence,
    MorningBriefSettings,
    Notification,
    NotificationDelivery,
    NotificationReceipt,
    TenantUser,
    User,
)
from app.models.billing.billing import PersonalBillingAccount
from app.models.managers.job_manager import JobManager
from app.models.notifications.morning_brief import MorningBriefWriter
from app.services.notifications.messenger import messenger_service
from app.services.social import protected_brief_handoff as protected
from app.services.social.native_brief_intent import NATIVE_EVENT
from app.services.social.native_morning_brief import JOB_TYPE, admit_due, save_settings
from scripts.migrations.schedule_commands import ScheduleCommands
from tests.shared.fixtures.personal_workspace import personal_world as personal_world
from tests.shared.legacy_enqueue import tick_tenant
from tests.shared.legacy_schedules import AgentTask
from tests.shared.payer_cleanup import purge_task_payer_consents
from tests.social.test_p20_t02_schedule_db import brief_world as brief_world
from tests.social.test_p20_t02_schedule_db import owner_scope
from tests.social.test_p22_t98_brief_custody_db import BEFORE, DEFINITION, DUE, LATE, NEXT, _execute
from tests.social.test_p22_t98_brief_writer_db import _configure, _legacy_tick, _opened
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

DAY = timedelta(days=1)
THIRD = NEXT + DAY


@pytest.fixture
async def protected_target(monkeypatch):
    schema = require_isolated_schema()
    assert schema not in {"public", "t12_drill"}
    # The harness, not the protected service, insists on a private disposable
    # PostgreSQL socket. No shared tests, external sends or runtime activation.
    async with async_session_maker() as db:
        assert await db.scalar(text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''"))
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", True)
    monkeypatch.setattr(settings, "BRIEF_WRITER_SELECTOR_ENABLED", False)
    monkeypatch.setattr(settings, "BRIEF_PROTECTED_HANDOFF_ENABLED", True)
    send = AsyncMock(side_effect=AssertionError("fixture must never invoke external transport"))
    monkeypatch.setattr(messenger_service, "send_notification", send)
    yield
    send.assert_not_awaited()


@pytest.fixture
async def lane(protected_target, brief_world):
    tenant, user = brief_world.tenants[0].id, brief_world.users[0].id
    case = SimpleNamespace(world=brief_world, tenant=tenant, user=user, accounts=[])
    try:
        yield case
    finally:
        await purge_task_payer_consents(tenant)
        async with async_session_maker() as db, db.begin():
            native = select(Notification.id).filter_by(tenant_id=tenant, related_entity_type=NATIVE_EVENT)
            await db.execute(delete(NotificationDelivery).where(NotificationDelivery.notification_id.in_(native)))
            await db.execute(delete(NotificationReceipt).where(NotificationReceipt.notification_id.in_(native)))
            await db.execute(delete(Notification).where(Notification.id.in_(native)))
            await db.execute(delete(Job).filter_by(tenant_id=tenant, job_type=JOB_TYPE))
            # This fixture owns the entire synthetic workspace. Its unrelated
            # scheduled job also records an audit event, which is RESTRICT.
            await db.execute(text("SELECT set_config('app.action_audit_retention', 'on', true)"))
            await db.execute(delete(ActionAuditEvent).filter_by(tenant_id=tenant))
            await db.execute(delete(PersonalBillingAccount).where(PersonalBillingAccount.id.in_(case.accounts)))


async def _alias(case, *, predecessor=False):
    with owner_scope(case.world):
        alias = await _configure(case.tenant, case.user, BEFORE - DAY if predecessor else BEFORE)
        account = await PersonalBillingAccount.objects.configure_self("1.00")
        case.accounts.append(account.id)
        await PersonalBillingAccount.objects.consent_task_payer(alias.id)
        event = None
        if predecessor:
            prior = await _legacy_tick(alias.id, DUE - DAY, LATE - DAY)
            event = await _execute(prior["job"].id, now=LATE - DAY)
    return alias, event


async def _review(case, alias):
    return await protected.review(case.user, alias.id, expected_due=DUE, now=BEFORE)


async def _transfer(case, alias, challenge):
    return await protected.transfer(case.user, alias.id, expected_due=DUE, now=BEFORE, confirmation=challenge)


async def _enroll(case, alias):
    with owner_scope(case.world):
        reviewed = await _review(case, alias)
        return await _transfer(case, alias, reviewed["confirmation"])


async def _native(case, sid, day):
    with tenant_scope(case.tenant):
        due, late = DUE + day * DAY, LATE + day * DAY
        job = await protected.tick_settings(case.tenant, sid, due, now=late)
        assert job is not None
        notification_id = await _execute(job, now=late)
    async with async_session_maker() as db:
        slot = await db.scalar(select(MorningBriefOccurrence).filter_by(tenant_id=case.tenant, job_id=job))
    return slot.id, notification_id


async def _reverse(case):
    with owner_scope(case.world):
        return await protected.reverse(case.user, expected_due=THIRD, now=NEXT + timedelta(hours=1))


async def test_exact_two_v2_receipts_and_first_restored_v1_preserve_original_alias(lane):
    case = lane
    alias, prior = await _alias(case, predecessor=True)
    sid = await _enroll(case, alias)
    with tenant_scope(case.tenant):
        # Only the named internal service can nominate this protected scope.
        assert (await tick_tenant(case.tenant, now=LATE, tz="Europe/Kirov"))["enqueued"] == 0
        with pytest.raises(protected.ProtectedBriefHeld):
            await admit_due(sid, DUE, now=LATE)
        jobs = await asyncio.gather(
            protected.tick_settings(case.tenant, sid, DUE, now=LATE),
            protected.tick_settings(case.tenant, sid, DUE, now=LATE),
        )
        assert len([job for job in jobs if job is not None]) == 1
        first_job = next(job for job in jobs if job is not None)
        # The second slot cannot replace an unresolved first claim.
        with pytest.raises(PermissionError, match="receipt_unsettled"):
            await protected.tick_settings(case.tenant, sid, NEXT, now=LATE + DAY)
        first = await _execute(first_job, now=LATE)
    second_slot, second = await _native(case, sid, 1)
    with tenant_scope(case.tenant), pytest.raises(PermissionError, match="native_claim_held"):
        await protected.tick_settings(case.tenant, sid, THIRD, now=LATE + 2 * DAY)
    assert await _reverse(case) == sid
    async with async_session_maker() as db:
        selected = await db.get(MorningBriefWriter, (case.tenant, case.user))
        saved = await db.get(AgentTask, alias.id)
        first_slot = await db.scalar(select(MorningBriefOccurrence.id).filter_by(job_id=first_job))
        assert (selected.writer, selected.generation, selected.next_due_at) == ("legacy", 2, THIRD)
        assert saved.is_active and saved.payload == alias.payload and saved.next_run_at == THIRD
    with tenant_scope(case.tenant):
        assert (await tick_tenant(case.tenant, now=LATE + 2 * DAY, tz="Europe/Kirov"))["enqueued"] == 1
        assert (await tick_tenant(case.tenant, now=LATE + 2 * DAY, tz="Europe/Kirov"))["enqueued"] == 0
        async with async_session_maker() as db:
            restored_job = await db.scalar(
                select(Job.id).filter_by(tenant_id=case.tenant, agent_task_id=alias.id, status="pending")
            )
        restored = await _execute(restored_job, now=LATE + 2 * DAY)
        # Subsequent ordinary alias cadence is possible only after the first
        # restored v1 receipt exists. No native maintenance loop was added.
        assert (await tick_tenant(case.tenant, now=LATE + 3 * DAY, tz="Europe/Kirov"))["enqueued"] == 1
    with owner_scope(case.world):
        for eid, origin, due in (
            (prior, ("social_morning_brief", alias.id), DUE - DAY),
            (first, (NATIVE_EVENT, first_slot), DUE),
            (second, (NATIVE_EVENT, second_slot), NEXT),
            (restored, ("social_morning_brief", alias.id), THIRD),
        ):
            await _opened(case.tenant, case.user, eid, expected_origin=origin, due=due)
        # The canonical legacy pause still works after restoration. It
        # does not use native settings revocation or remove the tombstone.
        paused = await ScheduleCommands().stop(alias.id, is_active=False)
        assert paused is not None and not paused.is_active
    with tenant_scope(case.tenant):
        assert (await tick_tenant(case.tenant, now=LATE + 4 * DAY, tz="Europe/Kirov"))["enqueued"] == 0


async def test_other_owner_scope_cannot_confirm_and_a_review_is_one_use(lane):
    case = lane
    alias, _ = await _alias(case)
    with owner_scope(case.world):
        confirmation = (await _review(case, alias))["confirmation"]
        with pytest.raises(protected.ProtectedBriefHeld):
            await _transfer(case, alias, confirmation + "x")
    with owner_scope(case.world, user_index=1), pytest.raises(PermissionError):
        await _transfer(case, alias, confirmation)
    with owner_scope(case.world):
        sid = await _transfer(case, alias, confirmation)
        with pytest.raises(protected.ProtectedBriefHeld):
            await _transfer(case, alias, confirmation)
    with tenant_scope(case.world.tenants[1].id):
        assert await protected.tick_settings(case.world.tenants[1].id, sid, DUE, now=LATE) is None


async def test_confirmation_rejects_exact_payer_settings_drift_before_transfer(lane):
    case = lane
    alias, _ = await _alias(case)
    with owner_scope(case.world):
        confirmation = (await _review(case, alias))["confirmation"]
        await PersonalBillingAccount.objects.configure_self("2.00")
        with pytest.raises(protected.ProtectedBriefHeld):
            await _transfer(case, alias, confirmation)
    async with async_session_maker() as db:
        assert await db.get(MorningBriefWriter, (case.tenant, case.user)) is None
        assert (await db.get(AgentTask, alias.id)).next_run_at == DUE


@pytest.mark.parametrize("reason", ["revoked", "row_busy", "receipt_busy"])
async def test_held_restored_owner_does_not_block_unrelated_due_schedule(lane, reason, monkeypatch):
    case = lane
    alias, _ = await _alias(case)
    sid = await _enroll(case, alias)
    await _native(case, sid, 0)
    _, receipt_id = await _native(case, sid, 1)
    await _reverse(case)
    clock = LATE + 2 * DAY
    async with async_session_maker() as db, db.begin():
        if reason == "revoked":
            account = await db.get(PersonalBillingAccount, case.accounts[0])
            account.is_active = False
        other = AgentTask(
            tenant_id=case.tenant,
            name="Unrelated synthetic cleanup schedule",
            job_type="prune",
            cron_expr="0 6 * * *",
            next_run_at=THIRD,
        )
        db.add(other)
        await db.flush()
        other_id = other.id
    with tenant_scope(case.tenant):
        async with async_session_maker() as blocker, blocker.begin():
            if reason == "row_busy":
                assert await blocker.scalar(select(User.id).filter_by(id=case.user).with_for_update()) == case.user
            if reason == "receipt_busy":

                @asynccontextmanager
                async def keep_receipt_update_open():
                    yield blocker

                # Keep the actual recipient's authorized mark-read UPDATE
                # open while a separate scheduler transaction hits the row.
                with monkeypatch.context() as scoped, owner_scope(case.world):
                    scoped.setattr(NotificationReceipt.objects, "_get_owned_session", keep_receipt_update_open)
                    assert await NotificationReceipt.objects.mark_read(case.user, [receipt_id]) == 1
            stats = await asyncio.wait_for(tick_tenant(case.tenant, now=clock, tz="Europe/Kirov"), timeout=10)
        assert stats == {"due": 2, "enqueued": 1, "failed": 0}
    async with async_session_maker() as db:
        selected = await db.get(MorningBriefWriter, (case.tenant, case.user))
        assert selected.next_due_at == (await db.get(AgentTask, alias.id)).next_run_at == THIRD
        assert selected.claim_job_id is None
        assert await db.scalar(select(Job.id).filter_by(tenant_id=case.tenant, agent_task_id=alias.id)) is None
        assert await db.scalar(select(Job.id).filter_by(tenant_id=case.tenant, agent_task_id=other_id)) is not None


async def test_real_native_final_handler_holds_after_authority_is_disabled(lane, monkeypatch):
    case = lane
    alias, _ = await _alias(case)
    sid = await _enroll(case, alias)
    with tenant_scope(case.tenant):
        job_id = await protected.tick_settings(case.tenant, sid, DUE, now=LATE)
        acquired = await JobManager.claim_job(job_id, now=LATE)
        assert acquired is not None
        cookie = bind(ProgressSession(JobClaim.capture(acquired)))
        try:
            monkeypatch.setattr(settings, "BRIEF_PROTECTED_HANDOFF_ENABLED", False)
            with pytest.raises(protected.ProtectedBriefHeld, match=protected.HOLD):
                await HANDLERS[JOB_TYPE]({})
        finally:
            unbind(cookie)
    async with async_session_maker() as db:
        slot = await db.scalar(select(MorningBriefOccurrence).filter_by(tenant_id=case.tenant, job_id=job_id))
        assert slot.notification_id is None
        assert (
            await db.scalar(select(Notification.id).filter_by(tenant_id=case.tenant, related_entity_type=NATIVE_EVENT))
            is None
        )


@pytest.mark.parametrize("control", ["flag_off", "payer_drift", "master_off"])
async def test_owner_can_stop_protected_native_delivery_without_delivery_authority(lane, control, monkeypatch):
    case = lane
    alias, _ = await _alias(case)
    sid = await _enroll(case, alias)
    with tenant_scope(case.tenant):
        job_id = await protected.tick_settings(case.tenant, sid, DUE, now=LATE)
        acquired = await JobManager.claim_job(job_id, now=LATE)
        assert acquired is not None

    if control == "flag_off":
        monkeypatch.setattr(settings, "BRIEF_PROTECTED_HANDOFF_ENABLED", False)
    elif control == "master_off":
        monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", False)
    else:
        async with async_session_maker() as db, db.begin():
            account = await db.get(PersonalBillingAccount, case.accounts[0])
            account.is_active = False
        monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", True)

    async def stop(*, expected_revision=1):
        return await save_settings(
            user_id=case.user, expected_revision=expected_revision, enabled=False, inbox_consent=False, **DEFINITION
        )

    wrong_actor = "native_brief_disabled" if control == "master_off" else "recipient_unavailable"
    with owner_scope(case.world, user_index=1), pytest.raises(PermissionError, match=wrong_actor):
        await stop()
    with owner_scope(case.world), pytest.raises(PermissionError, match="revision_changed"):
        await stop(expected_revision=0)

    # The supplied actor scope does not replace current web grants.
    async with async_session_maker() as db, db.begin():
        membership = await db.get(TenantUser, case.world.memberships[0].id)
        membership.role_id = case.world.roles["viewer"].id
    with owner_scope(case.world), pytest.raises(PermissionError):
        await stop()
    async with async_session_maker() as db, db.begin():
        membership = await db.get(TenantUser, case.world.memberships[0].id)
        membership.role_id = case.world.roles["owner"].id

    with owner_scope(case.world):
        row = await stop()
        assert (row.id, row.enabled, row.inbox_consent, row.revision, row.next_due_at) == (sid, False, False, 2, None)
    if control == "master_off":
        with owner_scope(case.world), pytest.raises(PermissionError, match="^native_brief_disabled$"):
            await save_settings(user_id=case.user, expected_revision=2, enabled=True, inbox_consent=True, **DEFINITION)
        # Even a stop does not open the ordinary settings route once HOLD exists.
        with owner_scope(case.world), pytest.raises(PermissionError, match="^native_brief_disabled$"):
            await stop(expected_revision=2)
        monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", True)

    monkeypatch.setattr(settings, "BRIEF_PROTECTED_HANDOFF_ENABLED", True)
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    if control == "payer_drift":
        async with async_session_maker() as db, db.begin():
            (await db.get(PersonalBillingAccount, case.accounts[0])).is_active = True

    with owner_scope(case.world), pytest.raises(PermissionError, match="brief_writer_configuration_held"):
        await save_settings(
            user_id=case.user, expected_revision=2, enabled=True, inbox_consent=True, now=NEXT, **DEFINITION
        )
    with tenant_scope(case.tenant):
        assert await protected.tick_settings(case.tenant, sid, NEXT, now=LATE + DAY) is None
        cookie = bind(ProgressSession(JobClaim.capture(acquired)))
        try:
            assert await HANDLERS[JOB_TYPE]({}) == {"status": "skipped", "reason": "native_brief_revision_changed"}
        finally:
            unbind(cookie)
    async with async_session_maker() as db:
        selected = await db.get(MorningBriefWriter, (case.tenant, case.user))
        slot = await db.scalar(select(MorningBriefOccurrence).filter_by(tenant_id=case.tenant, job_id=job_id))
        assert (selected.writer, selected.generation, selected.claim_job_id, selected.claim_generation) == (
            "hold",
            2,
            None,
            None,
        )
        assert selected.next_due_at is None and slot.notification_id is None
        assert not (await db.get(AgentTask, alias.id)).is_active
        assert list(await db.scalars(select(Job.id).filter_by(tenant_id=case.tenant))) == [job_id]
        assert (
            await db.scalar(select(Notification.id).filter_by(tenant_id=case.tenant, related_entity_type=NATIVE_EVENT))
            is None
        )


async def test_master_off_does_not_open_ordinary_native_settings(lane, monkeypatch):
    case = lane
    with owner_scope(case.world):
        created = await save_settings(
            user_id=case.user, expected_revision=0, enabled=True, inbox_consent=True, now=BEFORE, **DEFINITION
        )
        monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", False)
        with pytest.raises(PermissionError, match="^native_brief_disabled$"):
            await save_settings(
                user_id=case.user, expected_revision=1, enabled=False, inbox_consent=False, **DEFINITION
            )
    async with async_session_maker() as db:
        row = await db.get(MorningBriefSettings, created.id)
        assert (row.revision, row.enabled, row.inbox_consent, row.next_due_at) == (1, True, True, DUE)
        assert await db.get(MorningBriefWriter, (case.tenant, case.user)) is None
        assert await db.scalar(select(Job.id).filter_by(tenant_id=case.tenant)) is None
