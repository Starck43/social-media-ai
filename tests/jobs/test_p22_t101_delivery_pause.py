"""The T101 delivery hold applies even with the earlier rollout switches on."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.core.tenant_context import tenant_scope
from app.jobs.job_handlers.social_brief import handle_social_brief
from app.models.managers.job_manager import JobManager
from app.services.digest import native_subscriptions, protected_handoff, subscriptions
from app.services.notifications.reminders import ReminderNotifications
from app.services.social import brief_schedule, native_morning_brief
from app.tasks.schedule_storage import delivery_paused

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


async def test_no_configuration_or_admission_with_rollout_enabled(monkeypatch):
    for flag in (
        "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED",
        "DIGEST_PROTECTED_HANDOFF_ENABLED",
        "NATIVE_MORNING_BRIEF_ENABLED",
    ):
        monkeypatch.setattr(settings, flag, True)
    with pytest.raises(PermissionError, match="scheduled_delivery_paused"):
        await subscriptions.configure(None, 1, "week", timezone_name="UTC")
    with pytest.raises(PermissionError, match="scheduled_delivery_paused"):
        await brief_schedule.configure_schedule(1, 1, local_time="07:00", timezone_name="UTC")
    with pytest.raises(PermissionError, match="scheduled_delivery_paused"):
        await native_morning_brief.save_settings(
            user_id=1,
            expected_revision=0,
            enabled=True,
            inbox_consent=True,
            local_time="07:00",
            timezone_name="UTC",
            days=1,
        )
    assert await native_morning_brief.admit_due(1, NOW, now=NOW) is None
    assert await native_subscriptions.admit_due_subscription(1, NOW, now=NOW) is None
    for tick in (native_subscriptions.tick_isolated_subscription, protected_handoff.tick_subscription):
        assert await tick(1, 1, now=NOW) == {"due": 0, "enqueued": 0, "failed": 0}
    for kind in ("social.brief", "social.brief.native", "digest.subscription"):
        with pytest.raises(PermissionError, match="scheduled_delivery_paused"):
            await JobManager().enqueue(kind)
        with pytest.raises(PermissionError, match="scheduled_delivery_paused"):
            await JobManager().enqueue(kind, agent_task_id=1)
    assert not any(delivery_paused(kind) for kind in ("digest", "collect", "analyze", "planner.events.daily"))


async def test_queued_delivery_and_notification_retry_cannot_publish(monkeypatch):
    monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", True)
    monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", True)
    load = AsyncMock()
    with tenant_scope(1):
        assert (await handle_social_brief({"agent_task_id": 1}, load_task=load))["status"] == "skipped"
        load.assert_not_awaited()
        assert (await native_morning_brief.handle_native_brief({}))["status"] == "skipped"
        assert (await subscriptions.handle_subscription({}))["status"] == "skipped"
        assert await brief_schedule.publish_dispatch(None, task_id=1, task_config_token="", scheduled_for=NOW) is None
        record = SimpleNamespace(tenant_id=1, expires_at=None)
        assert await ReminderNotifications()._brief_rights(None, record, record, record, record, record, record) is None
