"""Offline gate for the dormant application admission, no DB connections."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.core.config import Settings, settings
from app.services.digest.native_subscriptions import admit_due_subscription, native_job

__source_only__ = True


async def test_native_is_default_off_and_an_admission_returns_without_database(monkeypatch):
    assert Settings.model_fields["DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED"].default is False
    monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", False)
    now = datetime(2026, 12, 14, 6, tzinfo=timezone.utc)
    assert await admit_due_subscription(1, now, now=now) is None
    assert not native_job(SimpleNamespace(agent_task_id=None, initiated_by_user_id=None))


@pytest.mark.parametrize("task_id, actor_id", [(1, None), (None, 1), (1, 1)])
def test_alias_or_manual_actor_cannot_identify_a_native_job(monkeypatch, task_id, actor_id):
    monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", True)
    assert not native_job(SimpleNamespace(agent_task_id=task_id, initiated_by_user_id=actor_id))
