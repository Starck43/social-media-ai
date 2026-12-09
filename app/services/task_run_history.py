"""Bounded execution details; compact receipts retain replay protection."""

from sqlalchemy import Text, cast, func, select

from app.core.config import settings
from app.models import DigestSubscription, Job
from app.models.planner import TaskRun

TERMINAL = ("done", "failed", "cancelled", "skipped")


async def compact_history(session, tenant_id, task_id):
    # Subscription content is accumulated over runs, including while paused.
    # Keep its provenance available for fresh permission resolution until a
    # subscription-specific archival policy can retain it independently.
    if (
        await session.scalar(
            select(DigestSubscription.id).where(
                DigestSubscription.tenant_id == tenant_id,
                DigestSubscription.task_id == task_id,
            )
        )
        is not None
    ):
        return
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
            .limit(100)
            .with_for_update(skip_locked=True)
        )
    )
    for run in rows:
        run.admitted_inputs_encrypted = ""
        run.checkpoint_encrypted = None
        run.result = {"history_expired": True}


async def compact_tenant_history(session, tenant_id):
    """Periodic catch-up also applies a reduced limit to old, inactive tasks."""
    task_ids = list(
        await session.scalars(
            select(TaskRun.task_id)
            .where(
                TaskRun.tenant_id == tenant_id,
                TaskRun.status.in_(TERMINAL),
                TaskRun.admitted_inputs_encrypted != "",
                TaskRun.task_id.not_in(
                    select(DigestSubscription.task_id).where(DigestSubscription.tenant_id == tenant_id)
                ),
            )
            .group_by(TaskRun.task_id)
            .having(func.count() > settings.TASK_RUN_HISTORY_LIMIT)
            .order_by(TaskRun.task_id)
            .limit(100)
        )
    )
    for task_id in task_ids:
        await compact_history(session, tenant_id, task_id)
    # Jobs keep minimal accounting/audit identity. Skip locked generations rather
    # than inverting the lifecycle's Job -> Run lock order.
    jobs = list(
        await session.scalars(
            select(Job)
            .join(TaskRun, ((TaskRun.tenant_id == Job.tenant_id) & (TaskRun.id == Job.task_run_id)))
            .where(
                Job.tenant_id == tenant_id,
                TaskRun.admitted_inputs_encrypted == "",
                Job.status.in_(TERMINAL),
                (cast(Job.result, Text).not_in(("null",)) | Job.error.is_not(None)),
            )
            .order_by(Job.id)
            .limit(100)
            .with_for_update(of=Job, skip_locked=True)
        )
    )
    for job in jobs:
        job.result = None
        job.error = None
        job.payload = {}
