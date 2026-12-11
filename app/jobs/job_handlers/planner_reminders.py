"""Bounded dispatch of due planner reminders, commitment +24h escalations, and pending channel deliveries."""

from app.core.database import async_session_maker
from app.services.communications.commitments import commitment_service
from app.services.notifications.reminders import reminder_notifications
from app.services.planner.reminders import reminder_service

JOB_NAME = "planner.reminders.dispatch"


async def escalate_commitments(*, limit: int = 20, now=None) -> dict[str, int]:
    """Schedule bounded +24h commitment escalations for the active tenant before delivery dispatch."""
    async with async_session_maker() as session, session.begin():
        return await commitment_service.escalate_due_commitments(session, now=now, limit=limit)


async def handle_planner_reminders(payload):
    raw_limit = payload.get("limit", 20)
    if type(raw_limit) is not int or not 1 <= raw_limit <= 100:
        raise ValueError("invalid_reminder_dispatch_limit")
    due = await reminder_service.dispatch_due(limit=raw_limit)
    escalations = await escalate_commitments(limit=raw_limit)
    deliveries = await reminder_notifications.dispatch_pending(limit=raw_limit)
    return {"reminders": due, "escalations": escalations, "deliveries": deliveries}
