"""Synthetic PostgreSQL fixtures. The global pass and clock are transaction-rolled back."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select

from app.core.config import Settings, settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _notify_job_result
from app.models import Notification, NotificationReceipt
from app.models.integrations.connection import WorkspaceConnection
from app.models.notifications.delivery import NotificationDelivery
from app.models.notifications.notification import NotificationCleanup
from app.services.notifications.cleanup import cleanup_if_due, prune_events, prune_receipts
from app.services.notifications.quotas import managed_quota_alert
from app.types import NotificationType as Kind
from tests.shared.fixtures.personal_workspace import personal_world

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def emit(w, session, key=None, *, kind=Kind.API_ERROR, owners=(0,), tenant=0, message="synthetic", **kwargs):
    with tenant_scope(w.tenants[tenant].id):
        return await NotificationReceipt.objects.publish(
            session=session,
            recipient_user_ids=[w.users[i].id for i in owners],
            title="test",
            message=message,
            notification_type=kind,
            dedup_key=key,
            **kwargs,
        )


async def receipt(db, event, user):
    return await db.scalar(
        select(NotificationReceipt).where(
            NotificationReceipt.notification_id == event.id, NotificationReceipt.user_id == user.id
        )
    )


async def sweep(db, now):
    await db.flush()
    removed = await prune_receipts(db, now)
    await prune_events(db, now, removed)


async def test_interval_validated():
    assert Settings.model_fields["NOTIFICATION_CLEANUP_INTERVAL_HOURS"].default == 24
    for value in (0, -1, "1.5", "bad"):
        with pytest.raises(ValidationError):
            Settings(NOTIFICATION_CLEANUP_INTERVAL_HOURS=value)
    assert Settings(NOTIFICATION_CLEANUP_INTERVAL_HOURS="6").NOTIFICATION_CLEANUP_INTERVAL_HOURS == 6


async def test_deadlines_and_partial_replay(personal_world):
    w = personal_world
    now = datetime.now(timezone.utc)
    async with async_session_maker() as db:
        shared = await emit(w, db, "shared", owners=(0, 1))
        first, second = w.users[:2]
        (await receipt(db, shared, first)).read_at = now - timedelta(hours=24)
        shared.created_at = now - timedelta(days=7) + timedelta(seconds=1)
        near = await emit(w, db, kind=Kind.SYSTEM_UPDATE)
        (await receipt(db, near, first)).read_at = now - timedelta(hours=24) + timedelta(seconds=1)
        old = await emit(w, db, "job-outcome:51:attempt:1:True", kind=Kind.REPORT_READY)
        old.created_at = now - timedelta(days=3)
        (await receipt(db, old, first)).read_at = now
        historical = Notification(
            tenant_id=w.tenants[0].id,
            title="archive",
            message="safe",
            notification_type=Kind.SYSTEM_UPDATE,
            created_at=now - timedelta(days=7),
        )
        db.add(historical)
        await sweep(db, now)
        assert await receipt(db, shared, first) is None
        assert await receipt(db, shared, second)
        assert await receipt(db, near, first)
        assert await db.get(Notification, old.id) is None
        assert await db.get(Notification, historical.id) is None
        assert (await emit(w, db, "shared", owners=(0, 1))).id == shared.id
        assert await receipt(db, shared, first) is None
        await sweep(db, now + timedelta(seconds=1))
        assert await db.get(Notification, shared.id) is None
        assert await db.get(Notification, near.id) is None
        assert await emit(w, db, "shared", owners=(0, 1)) is None
        with pytest.raises(ValueError):
            await emit(w, db, "shared")
        with pytest.raises(ValueError):
            await emit(w, db, "shared", owners=(0, 1), message="different")


async def test_group_incidents_and_recover(personal_world):
    w = personal_world
    async with async_session_maker() as db:

        async def problem(key, **kwargs):
            return await emit(w, db, key, related_entity_type="source", related_entity_id=7, **kwargs)

        original = await problem("a")
        (await receipt(db, original, w.users[0])).read_at = datetime.now(timezone.utc)
        grouped = await problem("b")
        assert grouped.id == original.id and grouped.occurrences == 2 and "Повторений: 2" in grouped.message
        assert (await receipt(db, original, w.users[0])).read_at is None
        assert (await problem("a")).occurrences == 2
        assert (await problem("b")).occurrences == 2
        assert (await problem("c", owners=(1,))).id != original.id
        assert (await problem("d", message="different")).id != original.id
        other = await problem("a", tenant=1)
        assert other.id != original.id
        assert await problem("healthy", recovered=True, kind=Kind.REPORT_READY, owners=()) is None
        await sweep(db, datetime.now(timezone.utc))
        assert await db.get(Notification, original.id) is None
        assert await db.get(Notification, other.id)
        assert await problem("a") is None


async def test_delivery_reconnect_and_quota(personal_world):
    w = personal_world
    now = datetime.now(timezone.utc)
    actor = w.users[0]
    async with async_session_maker() as db:
        event = await emit(w, db)
        (await receipt(db, event, actor)).dismissed_at = now
        delivery = NotificationDelivery(
            tenant_id=event.tenant_id,
            user_id=actor.id,
            notification_id=event.id,
            channel="telegram",
            state="pending",
            next_attempt_at=now,
        )
        connection = WorkspaceConnection(
            tenant_id=event.tenant_id,
            owner_user_id=actor.id,
            platform="slack",
            provider_id="slack",
            auth_method="oauth2",
            schema_version=1,
            label="local",
            account_key=w.tag,
            config={},
            state="reauth",
        )
        db.add_all([delivery, connection])
        await db.flush()
        reconnect = await emit(
            w,
            db,
            "oauth_reauth:test",
            kind=Kind.SOURCE_AUTH_REQUIRED,
            related_entity_type="workspace_connection",
            related_entity_id=connection.id,
        )
        reconnect.created_at = reconnect.expires_at = now - timedelta(days=45)
        (await receipt(db, reconnect, actor)).read_at = now - timedelta(days=8)
        reset = now + timedelta(days=14)

        async def quota(level):
            await managed_quota_alert(db, holder_id=actor.id, used=level, limit=100, reset_at=reset)

        await quota(95)
        notices = select(Notification).where(
            Notification.tenant_id == event.tenant_id, Notification.related_entity_type == "managed_quota"
        )
        quota_event = (await db.scalars(notices)).one()
        await sweep(db, now + timedelta(days=8))
        assert await receipt(db, event, actor)
        assert await receipt(db, reconnect, actor)
        assert await receipt(db, quota_event, actor)
        (await receipt(db, quota_event, actor)).dismissed_at = now
        delivery.state = "sending"
        await sweep(db, now)
        assert await receipt(db, event, actor)
        assert await db.get(Notification, quota_event.id) is None
        await quota(80)
        assert (await db.scalars(notices)).all() == []
        await quota(100)
        delivery.state = "unknown"
        await sweep(db, now)
        assert await receipt(db, event, actor)
        delivery.state = "sent"
        connection.state = "verified"
        await sweep(db, reset)
        assert await db.get(Notification, reconnect.id) is None
        assert await db.get(Notification, event.id) is None
        assert (await db.scalars(notices)).all() == []


async def test_cadence_batch_and_worker_exclusion(personal_world):
    now = datetime.now(timezone.utc)
    async with async_session_maker() as db, async_session_maker() as concurrent:
        await db.execute(delete(NotificationCleanup))
        for _ in range(2):
            (await emit(personal_world, db)).created_at = now - timedelta(days=9)
        await db.flush()
        assert await cleanup_if_due(db, now, limit=1) == (1, 1)
        assert await cleanup_if_due(concurrent, now) is None
        assert await cleanup_if_due(db, now) == (1, 1)
        assert await cleanup_if_due(db, now) is None
        assert await cleanup_if_due(db, now + timedelta(hours=settings.NOTIFICATION_CLEANUP_INTERVAL_HOURS)) == (0, 0)


async def test_job_success_requires_address(personal_world):
    w = personal_world
    tenant = w.tenants[0].id
    with tenant_scope(tenant):
        job = SimpleNamespace(id=66, job_type="collect", agent_task_id=None, initiated_by_user_id=None, attempts=1)
        await _notify_job_result(job, success=True)
        assert not await Notification.objects.filter(notification_type=Kind.REPORT_READY)
        job.initiated_by_user_id = w.users[0].id
        await _notify_job_result(job, success=True)
        (event,) = await Notification.objects.filter(notification_type=Kind.REPORT_READY)
        async with async_session_maker() as db:
            assert await receipt(db, event, w.users[0])
            assert not await receipt(db, event, w.users[1])
