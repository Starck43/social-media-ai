"""Existing signed brief boundaries on disposable PG; intentionally no custody transfer."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import (
    Job,
    MorningBriefOccurrence,
    MorningBriefSettings,
    Notification,
    NotificationDelivery,
    NotificationReceipt,
)
from app.models.managers.job_manager import JobManager
from app.services.notifications.inbox import PersonalInbox
from app.services.notifications.messenger import messenger_service
from app.services.planner.legacy_migration import compatibility_writer
from app.services.social.brief_history import _message_token, delivered_window
from app.services.social.native_brief_intent import NATIVE_EVENT
from app.services.social.native_morning_brief import JOB_TYPE, admit_due, save_settings
from scripts.rehearse_task_fence import _check_target
from tests.shared.fixtures.personal_workspace import personal_world as personal_world
from tests.shared.legacy_admission import LegacyAdmission
from tests.shared.legacy_brief_dispatch import execute_comparison_job
from tests.shared.legacy_delivery import configure_schedule
from tests.shared.legacy_schedules import AgentTask
from tests.social.test_p20_t02_schedule_db import brief_world as brief_world
from tests.social.test_p20_t02_schedule_db import owner_scope

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
UTC = timezone.utc
DUE = datetime(2025, 12, 14, 6, tzinfo=UTC)
BEFORE = DUE - timedelta(hours=1)
LATE = DUE + timedelta(hours=18, minutes=3)
NEXT = DUE + timedelta(days=1)
DEFINITION = {"local_time": "09:00", "timezone_name": "Europe/Kirov", "days": 2}


@pytest.fixture
async def isolated(monkeypatch):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("private t12_drill required")
    async with async_session_maker() as db:
        await _check_target(db)
    monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", True)
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    send = AsyncMock(side_effect=AssertionError("no real external transport in Inbox custody witness"))
    monkeypatch.setattr(messenger_service, "send_notification", send)
    yield
    send.assert_not_awaited()


async def _execute(job_id, *, now):
    claim = await JobManager.claim_job(job_id, now=now)
    assert claim is not None
    result = await execute_comparison_job(claim)
    assert result["result"]["status"] == "queued"
    return result["result"]["notification_id"]


async def _receipt(tenant_id, notification_id, user_id):
    async with async_session_maker() as db:
        event = await db.scalar(select(Notification).filter_by(tenant_id=tenant_id, id=notification_id))
        assert event is not None
        recipients = list(await db.scalars(select(NotificationReceipt.user_id).filter_by(notification_id=event.id)))
        assert recipients == [user_id]
        assert (
            await db.scalar(select(NotificationDelivery.id).filter_by(tenant_id=tenant_id, notification_id=event.id))
            is None
        )
        return event


async def test_retained_signed_v1_alias_holds_native_configuration_and_preserves_exact_window(isolated, brief_world):
    tenant, user = brief_world.tenants[0].id, brief_world.users[0]
    with owner_scope(brief_world):
        task = await configure_schedule(
            tenant, user.id, **DEFINITION, channel="inbox", notify_confirmed=True, now=BEFORE
        )
        assert task.next_run_at == DUE
        with pytest.raises(PermissionError, match="^native_brief_legacy_owner_present$"):
            await save_settings(
                user_id=user.id, expected_revision=0, enabled=True, inbox_consent=True, now=BEFORE, **DEFINITION
            )
        admitted = await LegacyAdmission()._admit_task_run(task.id, now=LATE, scheduled=True, expected_next_run_at=DUE)
        assert admitted is not None and admitted["job"].agent_task_id == task.id
        notification_id = await _execute(admitted["job"].id, now=LATE)
        event = await _receipt(tenant, notification_id, user.id)
        token = _message_token(event)
        original = await delivered_window(tenant, user.id, token=token)
        assert original.origin == ("social_morning_brief", task.id)
        assert (original.start, original.end) == ((DUE - timedelta(days=1)).date(), DUE.date())
        assert "brief_id=" in (await PersonalInbox(user).destination(event))

    # Ordinary paused identity shape in an owned fixture, not a bridge or new writer.
    async with async_session_maker() as db, db.begin():
        stored = await db.get(AgentTask, task.id)
        assert stored.next_run_at == NEXT
        stored.is_active, stored.next_run_at = False, None
        await db.flush()
        await compatibility_writer.refresh_agent(db, stored)
    with owner_scope(brief_world):
        with pytest.raises(PermissionError, match="^native_brief_legacy_owner_present$"):
            await save_settings(
                user_id=user.id, expected_revision=0, enabled=True, inbox_consent=True, now=LATE, **DEFINITION
            )
        assert await delivered_window(tenant, user.id, token=token) == original
        assert await delivered_window(tenant, user.id, notification_id=notification_id) == original
    with owner_scope(brief_world, user_index=1), pytest.raises(PermissionError):
        await delivered_window(tenant, brief_world.users[1].id, token=token)
    async with async_session_maker() as db:
        stored = await db.get(AgentTask, task.id)
        assert (stored.is_active, stored.next_run_at, stored.job_type, stored.payload) == (
            False,
            None,
            "social.brief",
            task.payload,
        )
        assert await db.scalar(select(MorningBriefSettings.id).filter_by(tenant_id=tenant, user_id=user.id)) is None
        assert await db.scalar(select(Job.id).filter_by(tenant_id=tenant, job_type=JOB_TYPE)) is None
    assert (await _receipt(tenant, notification_id, user.id)).message == event.message


async def test_disabled_native_history_holds_legacy_configuration_without_losing_signed_receipt(isolated, brief_world):
    tenant, user = brief_world.tenants[0].id, brief_world.users[0]
    with owner_scope(brief_world):
        native = await save_settings(
            user_id=user.id, expected_revision=0, enabled=True, inbox_consent=True, now=BEFORE, **DEFINITION
        )
        with pytest.raises(ValueError, match="^brief_schedule_native_owner_present$"):
            await configure_schedule(tenant, user.id, **DEFINITION, channel="inbox", notify_confirmed=True, now=BEFORE)
        job_id = await admit_due(native.id, DUE, now=LATE)
        assert job_id is not None
        notification_id = await _execute(job_id, now=LATE)
        event = await _receipt(tenant, notification_id, user.id)
        token = _message_token(event)
        original = await delivered_window(tenant, user.id, token=token)
        assert original.origin == (NATIVE_EVENT, event.related_entity_id)
        assert (original.start, original.end) == ((DUE - timedelta(days=1)).date(), DUE.date())
        disabled = await save_settings(
            user_id=user.id,
            expected_revision=native.revision,
            enabled=False,
            inbox_consent=False,
            now=LATE,
            **DEFINITION,
        )
        assert (disabled.id, disabled.revision, disabled.next_due_at) == (native.id, 2, None)
        with pytest.raises(ValueError, match="^brief_schedule_native_owner_present$"):
            await configure_schedule(tenant, user.id, **DEFINITION, channel="inbox", notify_confirmed=True, now=LATE)
        assert await admit_due(native.id, NEXT, now=NEXT) is None
        assert await delivered_window(tenant, user.id, token=token) == original
        assert await delivered_window(tenant, user.id, notification_id=notification_id) == original
    async with async_session_maker() as db:
        occurrence = await db.scalar(select(MorningBriefOccurrence).filter_by(tenant_id=tenant, job_id=job_id))
        assert (occurrence.settings_id, occurrence.settings_revision) == (native.id, native.revision)
        assert (occurrence.due_at, occurrence.notification_id, occurrence.intent_token) == (DUE, notification_id, token)
        assert await db.scalar(select(AgentTask.id).filter_by(tenant_id=tenant, job_type="social.brief")) is None
        # Read the real scoped FK rather than deleting any proof to demonstrate its risk.
        assert (
            await db.scalar(
                text(
                    "SELECT confdeltype::text FROM pg_catalog.pg_constraint WHERE contype = 'f' "
                    "AND conrelid = 't12_drill.morning_brief_occurrences'::regclass "
                    "AND confrelid = 't12_drill.morning_brief_settings'::regclass "
                    "AND array_length(conkey, 1) = 3"
                )
            )
            == "c"
        )
    assert (await _receipt(tenant, notification_id, user.id)).message == event.message
