"""Offline gate for the dormant application admission, no DB connections."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import Settings, settings
from app.services.digest import native_subscriptions
from app.services.digest.native_subscriptions import admit_due_subscription, native_job
from app.tasks import runner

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


@pytest.mark.parametrize(("enabled", "schema"), [(False, "t12_drill"), (True, "public"), (True, "test_schema")])
async def test_isolated_digest_tick_never_opens_an_ordinary_database(monkeypatch, enabled, schema):
    monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", enabled)
    monkeypatch.setattr(settings, "DB_SCHEMA", schema)

    def unexpected_database():
        pytest.fail("the isolated tick opened a database outside its declared lane")

    monkeypatch.setattr(native_subscriptions, "async_session_maker", unexpected_database)
    now = datetime(2026, 12, 14, 6, tzinfo=timezone.utc)
    assert await native_subscriptions.tick_isolated_subscription(1, 1, now=now) == {
        "due": 0,
        "enqueued": 0,
        "failed": 0,
    }


async def test_ordinary_tenant_tick_keeps_legacy_output_and_never_resolves_native_cursor(monkeypatch):
    now = datetime(2026, 12, 14, 6, tzinfo=timezone.utc)
    alias = SimpleNamespace(id=2, next_run_at=now)
    get_due = AsyncMock(return_value=[alias])
    legacy = AsyncMock(return_value={"status": "enqueued", "job": SimpleNamespace(id=3)})
    digest = AsyncMock()
    monkeypatch.setattr(runner.tasks, "get_due", get_due)
    monkeypatch.setattr(runner.tasks, "_admit_task_run", legacy)
    monkeypatch.setattr(native_subscriptions, "tick_isolated_subscription", digest)
    monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", True)
    assert await runner.tick_tenant(1, now=now, tz="UTC") == {"due": 1, "enqueued": 1, "failed": 0}
    get_due.assert_awaited_once_with(now)
    legacy.assert_awaited_once_with(2, now=now, scheduled=True, expected_next_run_at=now, timezone_name="UTC")
    digest.assert_not_awaited()


@pytest.mark.parametrize("isolated_tick", [False, True])
async def test_digest_admission_scopes_actor_order_and_nowait_to_the_explicit_path(monkeypatch, isolated_tick):
    # Only the historical fixture exercises the delivery protocol behind the T101 hold.
    monkeypatch.setattr("app.tasks.schedule_storage.PAUSED_DELIVERY_JOBS", frozenset())
    from contextlib import asynccontextmanager

    from sqlalchemy.dialects import postgresql

    from app.core.tenant_context import tenant_scope
    from app.services.digest import native_custody
    from app.services.planner.canonical_tasks import task_service

    order = []

    class Session:
        @asynccontextmanager
        async def begin(self):
            yield

        async def scalar(self, query):
            order.append("subscription")
            clause = str(query.compile(dialect=postgresql.dialect()))
            assert "FOR UPDATE" in clause and ("NOWAIT" in clause) is isolated_tick

    @asynccontextmanager
    async def session():
        yield Session()

    async def isolate(_session):
        order.append("isolated")

    async def actor(_session, _action, *, member_channel):
        assert member_channel == "web"
        order.append("actor")

    async def workspace(_session, tenant_id):
        assert tenant_id == 1
        order.append("workspace")

    monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", True)
    monkeypatch.setattr(native_subscriptions, "async_session_maker", session)
    monkeypatch.setattr(native_custody, "_isolated", isolate)
    monkeypatch.setattr(task_service, "_actor", actor)
    monkeypatch.setattr(native_subscriptions.JobManager, "lock_source_admission", workspace)

    due = datetime(2026, 12, 14, 6, tzinfo=timezone.utc)
    with tenant_scope(1):
        assert await admit_due_subscription(1, due, now=due, _isolated_tick=isolated_tick) is None
    expected = ["isolated", "actor"] if isolated_tick else []
    assert order == [*expected, "workspace", "subscription"]
