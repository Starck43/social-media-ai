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
    """Enqueue a job for an existing task and mark the task as triggered.

    `extra_payload` merges one-off overrides (e.g. a manual `--force-refresh`)
    into the job's payload without persisting them on the task row.

    Returns the created `Job` so callers can track it (run it now, poll its
    status, show it in a modal). A source-work conflict raises SourceJobBusy; callers must not
    claim its existing job as a new run of this task.
    """
    from app.core.tenant_context import tenant_scope
    from app.models.managers.agent_task_manager import AgentTaskManager

    with tenant_scope(task.tenant_id):
        receipt = await AgentTaskManager()._admit_task_run(
            task.id,
            now=datetime.now(timezone.utc),
            extra_payload=extra_payload,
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
