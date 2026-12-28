"""Owner-only quota signals on disposable PostgreSQL. Only VK HTTP is synthetic."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, func, select, update

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.models import Notification, NotificationPreference, NotificationReceipt, TenantUser
from app.models.planner import Task
from app.models.planner.task_run import TaskSearchBatch
from app.models.tenancy.service_plan import SearchDailyUsage, UserServicePlan
from app.services.notifications.inbox import PersonalInbox
from app.services.notifications.preferences import DISPLAY_DEFAULTS
from app.services.notifications.quotas import managed_quota_alert, threshold
from app.services.task_search_batches import action, allowance, preview
from app.services.workspace.today import TodayRepository
from tests.jobs.test_p22_t165_schedule_db import _execute, _jobs, _notifications, _tick
from tests.jobs.test_p22_t166_batches_db import install_policy, provider

pytest_plugins = ("tests.jobs.test_p22_t165_schedule_db",)
pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


async def test_finite_integer_thresholds():
    assert [threshold(n, 1000) for n in (799, 800, 949, 950, 999, 1000, 1001)] == [None, 80, 80, 95, 95, 100, 100]
    assert [threshold(100, limit) for limit in (None, False, 0, -1)] == [None] * 4
    assert threshold(8 * 10**17 - 1, 10**18) is None


async def test_managed_jump_concurrency_period_owner_and_preferences(workspace):
    actor, other = workspace.user, workspace.other_user
    reset = datetime.now(timezone.utc) + timedelta(days=5)

    async def send(used, *, period=reset, limit=100):
        async with async_session_maker() as db, db.begin():
            await managed_quota_alert(db, holder_id=actor.id, used=used, limit=limit, reset_at=period)

    await send(100, limit=None)
    await send(79)
    await send(100, period=reset - timedelta(days=10))
    with workspace.scope():
        assert not await PersonalInbox(actor).entries()
    await asyncio.gather(send(95), send(95), send(95))
    await send(80)
    with workspace.scope():
        inbox = PersonalInbox(actor)
        (entry,) = await inbox.entries()
        assert entry.category == "limits" and "95%" in entry.event.title
        assert entry.destination == "/web/settings?tab=tariff#account-tariff"
        assert entry.event.expires_at == reset
        assert await Notification.objects.get(id=entry.event.id) is None
        with permission_scope(other, member_grants=workspace_grants("viewer")):
            assert not await PersonalInbox(other).entries()
            assert not await PersonalInbox(other).read(entry.event.id)
        assert not await PersonalInbox(other).destination(entry.event)
    await send(103)
    await send(80, period=reset + timedelta(days=30))
    with workspace.scope(1):
        entries = await PersonalInbox(actor).entries()
        assert len(entries) == 3
        assert entries[1].event.severity == "action_required" and "100%" in entries[1].event.title
        assert entries[1].group_key == entry.group_key != entries[0].group_key
        repo = TodayRepository()
        assert [event.id for event in await repo.quota_alerts(actor.id)] == [e.event.id for e in entries[:2]]
        prefs = {**DISPLAY_DEFAULTS, "categories": {**DISPLAY_DEFAULTS["categories"], "limits": "off"}}
        await NotificationPreference.objects.save_for_user(actor.id, prefs)
        assert not await repo.quota_alerts(actor.id)
        assert len(await PersonalInbox(actor).entries()) == 3
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(TenantUser)
            .where(TenantUser.tenant_id == entry.event.tenant_id, TenantUser.user_id == actor.id)
            .values(is_active=False)
        )
    # A different eligible workspace cannot replay a prior threshold.
    await send(100)
    with workspace.scope(1):
        assert not await PersonalInbox(actor).entries()
    async with async_session_maker() as db:
        assert (
            await db.scalar(select(func.count(NotificationReceipt.id)).where(NotificationReceipt.user_id == actor.id))
            == 3
        )


async def test_search_worker_accounting_owner_inbox_and_task_access(search, workspace, monkeypatch):
    calls = provider(monkeypatch, search.start, 100)
    with search.scope():
        await action(search.task, search.revision, 0, "options", {"daily": 2})
    assert (await _tick(search))["enqueued"] == 1
    (run,) = await _jobs(search)
    assert await _execute(search, run) == "done"
    assert calls == [(0, 2)]
    with search.scope():
        inbox = PersonalInbox(workspace.user)
        (entry,) = await inbox.entries(related_entity_types=["search_quota"])
        assert entry.destination == f"/web/tasks/{search.task}" and "100%" in entry.event.title
        assert entry.category == "limits" and entry.event.severity == "action_required"
        snapshot = await inbox.snapshot(search.tenant)
        assert any(
            item["destination"] == f"/notifications/open/{entry.event.id}" and item["category"] == "limits"
            for item in snapshot["notifications"]
        )
        assert not await Notification.objects.filter(related_entity_type="search_quota")
        async with async_session_maker() as db, db.begin():
            row = await db.get(TaskSearchBatch, run.id)
            assert row.status == "daily"
            usage = await db.get(
                SearchDailyUsage, (search.owner, datetime.fromisoformat(row.snapshot["budget"]["day"]).date())
            )
            assert usage.usage["settled"]["total"] == row.snapshot["counts"]
            await db.execute(update(Task).where(Task.id == search.task).values(visibility="workspace"))
        other = workspace.other_user
        with permission_scope(other, member_grants=workspace_grants("viewer")):
            assert not await PersonalInbox(other).entries(notification_id=entry.event.id)
            async with async_session_maker() as db:
                view = await preview(db, await db.get(Task, search.task), (search.tenant, other.id, "viewer"))
                assert view["remaining"] is None and not view["options"] and not view["limits"]
                assert "остаток" not in view["report"]
        # Task visibility grants history access, not another user's actionable dashboard warning.
        assert not await _notifications(search, other, "viewer")
        (notice,) = await _notifications(search, workspace.user)
        assert notice["run_id"] == run.id and notice["can_skip"]
        assert "сохранено уникальных 2" in notice["progress"] and "остаток" not in notice["progress"]
        async with async_session_maker() as db, db.begin():
            await db.execute(update(Task).where(Task.id == search.task).values(owner_user_id=other.id))
        assert not await inbox.entries(notification_id=entry.event.id)


async def test_concurrent_reservation_alone_cannot_trigger_plan_warning(search, workspace, monkeypatch):
    calls = provider(monkeypatch, search.start, 100)
    await install_policy(search.owner)
    try:
        monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", True)
        other = SimpleNamespace(id=search.task + 1000, owner_user_id=search.owner, tenant_id=workspace.tenants[1].id)
        async with async_session_maker() as db, db.begin():
            held = await allowance(db, other, 1, search.owner, SimpleNamespace(steps=[]), reserve=True)
            assert held["limits"]["scanned"] == 100
        # The fixture limits saved posts to two. Scanning is independently
        # bounded, otherwise VK reads ten rows and hits the per-run post cap.
        with search.scope():
            await action(search.task, search.revision, 0, "options", {"scanned": 2})
        assert (await _tick(search))["enqueued"] == 1
        (run,) = await _jobs(search)
        assert await _execute(search, run) == "done"
        assert calls == [(0, 2)]
        with search.scope():
            assert not await PersonalInbox(workspace.user).entries(related_entity_types=["search_quota"])
        async with async_session_maker() as db:
            row = await db.get(TaskSearchBatch, run.id)
            assert row.status == "more" and row.snapshot["budget"]["daily"]["scanned"] == 10
            day = await db.get(SearchDailyUsage, (search.owner, datetime.fromisoformat(held["day"]).date()))
            assert day.usage["total"]["scanned"] == 102 and day.usage["settled"]["total"]["scanned"] == 2
    finally:
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(UserServicePlan).where(UserServicePlan.user_id == search.owner))


async def test_notification_lock_timeout_does_not_roll_back_search(search, workspace, monkeypatch):
    calls = provider(monkeypatch, search.start, 100)
    with search.scope():
        await action(search.task, search.revision, 0, "options", {"daily": 2})
    assert (await _tick(search))["enqueued"] == 1
    (run,) = await _jobs(search)
    async with async_session_maker() as lock, lock.begin():
        await lock.execute(select(func.pg_advisory_xact_lock(22171, search.owner)))
        assert await asyncio.wait_for(_execute(search, run), timeout=15) == "done"
    assert calls == [(0, 2)]
    with search.scope():
        assert not await PersonalInbox(workspace.user).entries(related_entity_types=["search_quota"])
        with pytest.raises(ValueError, match="search_blocked"):
            await action(search.task, search.revision, run.id, "continue")
    async with async_session_maker() as db:
        row = await db.get(TaskSearchBatch, run.id)
        assert row.status == "daily" and row.snapshot["counts"]["saved"] == 2
