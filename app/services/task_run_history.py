"""Bounded execution details; compact receipts retain replay protection."""

from sqlalchemy import select

from app.core.config import settings
from app.models.planner import TaskRun

TERMINAL = ("done", "failed", "cancelled", "skipped")


async def compact_history(session, tenant_id, task_id):
    # Unknown outcomes still need their admitted snapshot for reconciliation.
    # Never delete Jobs: usage/audit records may refer to their numeric identity.
    rows = list(
        await session.scalars(
            select(TaskRun)
            .where(
                TaskRun.tenant_id == tenant_id,
                TaskRun.task_id == task_id,
                TaskRun.status.in_(TERMINAL),
                TaskRun.admitted_inputs_encrypted != "",
            )
            .order_by(TaskRun.id.desc())
            .offset(settings.TASK_RUN_HISTORY_LIMIT)
            .with_for_update()
        )
    )
    for run in rows:
        run.admitted_inputs_encrypted = ""
        run.checkpoint_encrypted = None
        run.result = {"history_expired": True}
