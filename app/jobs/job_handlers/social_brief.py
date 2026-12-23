"""Reject queued v1 jobs without consulting a retired schedule."""


async def handle_social_brief(payload, *, load_task=None):
    """Keep the old callback signature for jobs already in the queue."""
    from app.tasks.schedule_storage import delivery_paused

    reason = "scheduled_delivery_paused" if delivery_paused("social.brief") else "schedule_unavailable"
    return {"status": "skipped", "reason": reason}
