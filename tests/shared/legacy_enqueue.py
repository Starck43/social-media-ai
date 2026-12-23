"""Pre-retirement admission for historical comparisons and rollback tests only."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


async def enqueue_task_run(
    task: Any,
    extra_payload: dict[str, Any] | None = None,
    *,
    initiated_by_user_id: int | None = None,
) -> Any:
    """Compare historical manual launches using only their fixture flags."""
    from app.core.tenant_context import tenant_scope
    from app.models.managers.agent_task_manager import AgentTaskManager

    flags = extra_payload or {}
    if flags.keys() - {"_one_off", "force_refresh", "force_reanalyze", "synthetic", "manual"}:
        raise ValueError("Unknown manual fixture flag")

    class ManualAdmission(AgentTaskManager):
        @staticmethod
        async def _occurrence_payload(session, row, now, timezone_name):
            payload = await AgentTaskManager._occurrence_payload(session, row, now, timezone_name)
            payload.update({key: value for key, value in flags.items() if value is not None})
            return payload

    with tenant_scope(task.tenant_id):
        receipt = await ManualAdmission()._admit_task_run(
            task.id,
            now=datetime.now(timezone.utc),
            initiated_by_user_id=initiated_by_user_id,
        )
        if receipt is None:
            raise ValueError("Task run was not admitted for this workspace")
        if receipt["status"] == "busy":
            from app.jobs.source_activity import SourceJobBusy

            # Never return another task's job as a newly admitted run: inline
            # callers must not claim/execute it under the requested task.
            raise SourceJobBusy(receipt["job"])
        return receipt["job"]


async def get_due(now: datetime):
    """Observe pre-switch candidates in the current fixture workspace."""
    from app.core.database import async_session_maker
    from app.models.managers.agent_task_manager import AgentTaskManager
    from app.tasks.schedule_storage import delivery_paused, legacy_schedules_available

    tasks = AgentTaskManager()
    async with async_session_maker() as db:
        if not await legacy_schedules_available(db):
            return []
        due = await tasks.filter(session=db, is_active=True, next_run_at__lte=now).prefetch_related(
            "sources", "agent_scenario"
        )
    due = [row for row in due if not delivery_paused(row.job_type)]
    if not due:
        return []
    active = await tasks.get_workspace_active_source_ids()
    return [row for row in due if tasks._task_effectively_active(row, active)]


async def tick_tenant(
    tenant_id, now=None, tz=None, *, isolated_digest_subscription_id=None, protected_digest_subscription_id=None
):
    """Compare the old poll with explicit synthetic handoff targets."""
    from app.core.config import settings
    from app.core.tenant_context import current_tenant_id, is_bypass
    from app.models.managers.agent_task_manager import AgentTaskManager

    if is_bypass() or tenant_id != current_tenant_id():
        raise ValueError("The rehearsal requires the owning workspace")
    now = now or datetime.now(timezone.utc)
    due = await get_due(now)
    stats = {"due": len(due), "enqueued": 0, "failed": 0}
    for task in due:
        receipt = await AgentTaskManager()._admit_task_run(
            task.id,
            now=now,
            scheduled=True,
            expected_next_run_at=task.next_run_at,
            timezone_name=tz or settings.SCHEDULER_TIMEZONE,
            _scheduled_digest=task.job_type == "digest.subscription",
        )
        if receipt and receipt["status"] != "busy":
            stats["failed" if receipt["status"] == "invalid_schedule" else "enqueued"] += 1
    if isolated_digest_subscription_id is not None or protected_digest_subscription_id is not None:
        from app.services.digest.native_subscriptions import tick_isolated_subscription
        from app.services.digest.protected_handoff import tick_subscription

        for action, target in (
            (tick_isolated_subscription, isolated_digest_subscription_id),
            (tick_subscription, protected_digest_subscription_id),
        ):
            if target is not None:
                result = await action(tenant_id, target, now=now)
                for key in stats:
                    stats[key] += result[key]
    return stats
