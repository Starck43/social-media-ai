"""Global scheduler pass. All destructive operations share a transaction and a fixed batch limit."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import Notification as Event
from app.models import NotificationReceipt as Receipt
from app.models.notifications.delivery import NotificationDelivery
from app.models.notifications.notification import NotificationCleanup
from app.models.planner.reminder import PlannerReminder
from app.services.notifications.lifecycle import active_delivery, expired, preserve_history, receipt_due
from app.types import NotificationType

BATCH = 500


def unlinked():
    return (
        Event.related_entity_type.is_distinct_from("commitment_reminder"),
        ~select(PlannerReminder.id).where(PlannerReminder.notification_id == Event.id).exists(),
    )


async def prune_receipts(session, now, *, actor=None, cutoff=None, limit=BATCH):
    due = receipt_due(now)
    if actor is not None:
        due = (
            (Receipt.user_id == actor)
            & (Receipt.read_at < cutoff)
            & (Event.notification_type != NotificationType.SOURCE_AUTH_REQUIRED)
        )
    rows = (
        await session.execute(
            select(Receipt.id, Event)
            .join(Event, Event.id == Receipt.notification_id)
            .where(due, ~active_delivery(NotificationDelivery.user_id == Receipt.user_id), *unlinked())
            .order_by(Receipt.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    ).all()
    if rows:
        await preserve_history(session, [event for _, event in rows])
        await session.execute(delete(Receipt).where(Receipt.id.in_([rid for rid, _ in rows])))
    return [event.id for _, event in rows]


async def prune_events(session, now, removed, *, limit=BATCH, tenant_id=None, cutoff=None):
    due = or_(expired(now), Event.id.in_(removed))
    if tenant_id is not None:
        due = (Event.tenant_id == tenant_id) & (Event.created_at < cutoff) & expired(now)
    events = list(
        await session.scalars(
            select(Event)
            .where(
                due,
                *unlinked(),
                ~select(Receipt.id).where(Receipt.notification_id == Event.id).exists(),
            )
            .order_by(Event.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    if events:
        await preserve_history(session, events)
        await session.execute(delete(Event).where(Event.id.in_([event.id for event in events])))
    return len(events)


async def cleanup_if_due(session, now, *, limit=BATCH):
    """Caller owns the transaction. Leave the cursor due until the backlog drains."""
    if not await session.scalar(select(func.pg_try_advisory_xact_lock(22173, 0))):
        return None
    previous = await session.get(NotificationCleanup, 1)
    if previous and now - previous.completed_at < timedelta(hours=settings.NOTIFICATION_CLEANUP_INTERVAL_HOURS):
        return None
    removed = await prune_receipts(session, now, limit=limit)
    events = await prune_events(session, now, removed, limit=limit)
    if max(len(removed), events) < limit:
        await session.execute(
            insert(NotificationCleanup)
            .values(id=1, completed_at=now)
            .on_conflict_do_update(index_elements=["id"], set_={"completed_at": now})
        )
    return len(removed), events


async def tick_cleanup():
    async with async_session_maker() as session, session.begin():
        return await cleanup_if_due(session, datetime.now(timezone.utc))
