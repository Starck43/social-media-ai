"""Read-only probes for durable inputs to the three minute handlers."""

from datetime import timedelta

from sqlalchemy import literal, select

from app.models import DocumentApproval, Notification, NotificationDelivery, PlannerReminder
from app.models.communications.outbox import OutboxMessage, OutboxTarget
from app.models.planner import Task


def _present(order, *conditions):
    # EXISTS can discard ordering and choose a sequential scan for a generic
    # prepared plan. Read the first indexed candidate, even for an empty queue.
    return (
        select(1)
        .where(*conditions)
        .order_by(*order)
        .limit(literal(1, literal_execute=True))
        .scalar_subquery()
        .is_not(None)
    )


def _outbox(tenant, now):
    from app.services.communications.outbox_store import CLAIM_GRACE

    # Recovery runs before new claims and does not depend on the send time.
    abandoned = _present(
        (OutboxTarget.claimed_at,),
        OutboxTarget.tenant_id == tenant,
        OutboxTarget.state == literal("claimed", literal_execute=True),
        OutboxTarget.claimed_at <= now - CLAIM_GRACE,
    )
    ready = _present(
        (OutboxTarget.dispatch_after,),
        OutboxTarget.tenant_id == tenant,
        OutboxTarget.state == literal("approved", literal_execute=True),
        OutboxTarget.dispatch_after <= now,
        OutboxMessage.tenant_id == tenant,
        OutboxMessage.id == OutboxTarget.message_id,
        OutboxMessage.scheduled_at <= now,
    )
    return abandoned | ready


def _reminders(tenant, now):
    from app.services.communications.commitments import COMMITMENT_NOTIFICATION_TYPE, DEFAULT_ESCALATION_HOURS

    reminder = _present(
        (
            PlannerReminder.state,
            PlannerReminder.next_attempt_at,
        ),
        PlannerReminder.tenant_id == tenant,
        PlannerReminder.state.in_(("pending", "deferred")),
        PlannerReminder.next_attempt_at <= now,
    )
    delivery = _present(
        (
            NotificationDelivery.state,
            NotificationDelivery.next_attempt_at,
        ),
        NotificationDelivery.tenant_id == tenant,
        NotificationDelivery.state.in_(("pending", "sending")),
        NotificationDelivery.next_attempt_at <= now,
    )
    # The handler checks second-attempt deduplication under its own authority.
    escalation = _present(
        (Notification.related_entity_id,),
        NotificationDelivery.tenant_id == tenant,
        NotificationDelivery.state == "sent",
        NotificationDelivery.sent_at <= now - timedelta(hours=DEFAULT_ESCALATION_HOURS),
        NotificationDelivery.notification_id == Notification.id,
        Notification.tenant_id == tenant,
        Notification.related_entity_type == literal(COMMITMENT_NOTIFICATION_TYPE, literal_execute=True),
        Notification.dedup_key.like("%:attempt:1"),
        Task.tenant_id == tenant,
        Task.id == Notification.related_entity_id,
        Task.deleted_at.is_(None),
        Task.status.in_(("todo", "in_progress")),
    )
    return reminder | delivery | escalation


def due_probe(kind, tenant, now):
    """Build the admission probe, or return None for unconditional schedules."""
    if kind == "documents.approvals.expire":
        probe = _present(
            (DocumentApproval.expires_at,),
            DocumentApproval.tenant_id == tenant,
            DocumentApproval.status == literal("pending", literal_execute=True),
            DocumentApproval.expires_at <= now,
        )
    elif kind == "comms.outbox.dispatch":
        probe = _outbox(tenant, now)
    elif kind == "planner.reminders.dispatch":
        probe = _reminders(tenant, now)
    else:
        return None
    return select(probe)


async def has_due_work(db, kind, tenant, now):
    """Skip only a proven negative. Never advance a queue watermark here."""
    query = due_probe(kind, tenant, now)
    return query is None or await db.scalar(query) is not False
