"""Manual admission for pre-T100 comparisons and rollback tests only."""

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
