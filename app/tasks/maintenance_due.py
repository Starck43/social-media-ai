"""Read-only probes for durable inputs to the three minute handlers."""

from datetime import timedelta

from sqlalchemy import exists, select

from app.models import DocumentApproval, Notification, NotificationDelivery, PlannerReminder
from app.models.communications.outbox import OutboxMessage, OutboxTarget
from app.models.planner import Task


def _outbox(tenant, now):
    from app.services.communications.outbox_store import CLAIM_GRACE

    # Recovery runs before new claims and does not depend on the send time.
    abandoned = exists().where(
        OutboxTarget.tenant_id == tenant,
        OutboxTarget.state == "claimed",
        OutboxTarget.claimed_at <= now - CLAIM_GRACE,
    )
    ready = exists().where(
        OutboxTarget.tenant_id == tenant,
        OutboxTarget.state == "approved",
        OutboxTarget.dispatch_after <= now,
        OutboxMessage.tenant_id == tenant,
        OutboxMessage.id == OutboxTarget.message_id,
        OutboxMessage.scheduled_at <= now,
    )
    return abandoned | ready


def _reminders(tenant, now):
    from app.services.communications.commitments import COMMITMENT_NOTIFICATION_TYPE, DEFAULT_ESCALATION_HOURS

    reminder = exists().where(
        PlannerReminder.tenant_id == tenant,
        PlannerReminder.state.in_(("pending", "deferred")),
        PlannerReminder.next_attempt_at <= now,
    )
    delivery = exists().where(
        NotificationDelivery.tenant_id == tenant,
        NotificationDelivery.state.in_(("pending", "sending")),
        NotificationDelivery.next_attempt_at <= now,
    )
    # The handler checks second-attempt deduplication under its own authority.
    escalation = exists().where(
        NotificationDelivery.tenant_id == tenant,
        NotificationDelivery.state == "sent",
        NotificationDelivery.sent_at <= now - timedelta(hours=DEFAULT_ESCALATION_HOURS),
        NotificationDelivery.notification_id == Notification.id,
        Notification.tenant_id == tenant,
        Notification.related_entity_type == COMMITMENT_NOTIFICATION_TYPE,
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
        probe = exists().where(
            DocumentApproval.tenant_id == tenant,
            DocumentApproval.status == "pending",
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
