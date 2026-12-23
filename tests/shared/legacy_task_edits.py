"""Historical schedule edits for transfer, reversal and fixture setup only."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.core.permissions import require_permission
from app.types import ActionType

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.scheduling.agent_task import AgentTask


# Queued occurrences carry this snapshot from the time of admission.
PENDING_OCCURRENCE_FIELDS = (
    "job_type",
    "cron_expr",
    "payload",
    "agent_scenario_id",
    "next_run_at",
    "trigger_type",
    "trigger_config",
    "action_type",
    "rate_limit_per_hour",
    "cooldown_seconds",
    "dry_run",
)


@require_permission("agenttask", ActionType.UPDATE)
async def update_legacy_schedule(
    instance_id: int, *, session: "AsyncSession | None" = None, **values: Any
) -> "AgentTask | None":
    from app.models.managers.agent_task_manager import AgentTaskManager

    manager = AgentTaskManager()
    async with manager._get_owned_session(session) as db:
        current = await manager._lock_and_validate_update(db, instance_id, values)
        if current is None:
            return None
        replaces_pending = (values.get("is_active") is False and current.is_active is not False) or any(
            field in values and values[field] != getattr(current, field, None) for field in PENDING_OCCURRENCE_FIELDS
        )
        updated = await manager._update_row(instance_id, session=db, **values)
        if updated is not None:
            await manager._refresh_after_update(db, updated, replaces_pending=replaces_pending)
        return updated
