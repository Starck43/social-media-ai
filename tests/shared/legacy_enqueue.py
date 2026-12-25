"""Pre-retirement admission for historical comparisons and rollback tests only."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


async def create_legacy_job(*, agent_task_id: int, session=None, **fields: Any):
    """Restore a linked row as recorded, including a past claim or paused delivery.

    This fixture does not perform admission, rebuild snapshots or enqueue a run.
    Use the public manager for unlinked jobs.
    """
    from app.models.managers.job_manager import JobManager
    from app.tasks.schedule_storage import require_schedule_storage

    if agent_task_id is None:
        raise ValueError("Historical jobs require a schedule")
    jobs = JobManager()
    async with jobs._get_owned_session(session) as owned:
        await require_schedule_storage(owned)
        return await jobs._create_row(owned, agent_task_id=agent_task_id, **fields)


async def enqueue_legacy_job(
    job_type: str,
    payload: dict | None = None,
    *,
    agent_task_id: int,
    tenant_id: int | None = None,
    initiated_by_user_id: int | None = None,
    run_at: datetime | None = None,
    max_attempts: int | None = None,
    session=None,
):
    """Seed an existing linked job with the original transaction and queue checks."""
    from app.core.config import settings
    from app.models.managers.job_manager import JobManager
    from app.tasks.schedule_storage import delivery_paused, require_schedule_storage

    if delivery_paused(job_type):
        raise PermissionError("scheduled_delivery_paused")
    if agent_task_id is None:
        raise ValueError("Historical jobs require a schedule")
    jobs = JobManager()
    async with jobs._get_owned_session(session) as owned:
        await require_schedule_storage(owned)
        if job_type == "collect":
            from app.services.social.telegram_queue_selection import _snapshot_queue_bindings

            stamped = await jobs._apply_tenant(owned, {"tenant_id": tenant_id})
            tenant_id = stamped["tenant_id"]
            payload = await _snapshot_queue_bindings(owned, payload, tenant_id)
        return await jobs._create_row(
            session=owned,
            tenant_id=tenant_id,
            job_type=job_type,
            payload=payload or {},
            agent_task_id=agent_task_id,
            initiated_by_user_id=initiated_by_user_id,
            run_at=run_at or datetime.now(timezone.utc),
            max_attempts=max_attempts or settings.JOB_MAX_ATTEMPTS,
        )


async def admit_legacy_source_job(
    job_type: str,
    payload: dict,
    *,
    agent_task_id: int,
    tenant_id: int | None = None,
    initiated_by_user_id: int | None = None,
    run_at: datetime | None = None,
    session=None,
):
    """Compare a linked admission against the real source gate before inserting its fixture."""
    from app.core.tenant_context import current_tenant_id, is_bypass
    from app.jobs.source_activity import SOURCE_JOB_TYPES, SourceJobBusy, source_conflict
    from app.models.managers.job_manager import JobManager

    if job_type not in SOURCE_JOB_TYPES:
        raise ValueError("Source admission only accepts collect/analyze")
    jobs = JobManager()
    async with jobs._get_owned_session(session) as db:
        if tenant_id is None and not is_bypass():
            tenant_id = current_tenant_id()
        stamped = await jobs._apply_tenant(db, {"tenant_id": tenant_id})
        tenant_id = stamped["tenant_id"]
        await jobs.lock_source_admission(db, tenant_id)
        active_jobs, readers, active_sources = await jobs._source_activity_context(db, tenant_id)
        if active_jobs and agent_task_id not in readers:
            # Only historical admission needs the proposed schedule's membership.
            from sqlalchemy import select
            from sqlalchemy.orm import selectinload

            from scripts.migrations.schedule_archive import schedule_model

            schedule = await schedule_model(db)
            query = (
                select(schedule)
                .where(schedule.tenant_id == tenant_id, schedule.id == agent_task_id)
                .options(selectinload(schedule.sources))
                .execution_options(populate_existing=True)
            )
            row = (await db.execute(query)).scalar_one_or_none()
            if row is not None:
                readers[row.id] = {source.id for source in row.sources if source.tenant_id == tenant_id}
        existing = source_conflict(payload, agent_task_id, active_jobs, readers, active_sources)
        if existing is not None:
            if session is None:
                db.expunge(existing)
            raise SourceJobBusy(existing)
        return await enqueue_legacy_job(
            job_type,
            payload,
            agent_task_id=agent_task_id,
            tenant_id=tenant_id,
            initiated_by_user_id=initiated_by_user_id,
            run_at=run_at,
            session=db,
        )


async def enqueue_task_run(
    task: Any,
    extra_payload: dict[str, Any] | None = None,
    *,
    initiated_by_user_id: int | None = None,
) -> Any:
    """Compare historical manual launches using only their fixture flags."""
    from app.core.tenant_context import tenant_scope
    from tests.shared.legacy_admission import LegacyAdmission

    flags = extra_payload or {}
    if flags.keys() - {"_one_off", "force_refresh", "force_reanalyze", "synthetic", "manual"}:
        raise ValueError("Unknown manual fixture flag")

    class ManualAdmission(LegacyAdmission):
        @staticmethod
        async def _occurrence_payload(session, row, now, timezone_name):
            payload = await LegacyAdmission._occurrence_payload(session, row, now, timezone_name)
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
    from app.tasks.schedule_storage import delivery_paused, legacy_schedules_available
    from tests.shared.legacy_admission import LegacyAdmission

    tasks = LegacyAdmission()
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
    from tests.shared.legacy_admission import LegacyAdmission

    if is_bypass() or tenant_id != current_tenant_id():
        raise ValueError("The rehearsal requires the owning workspace")
    now = now or datetime.now(timezone.utc)
    due = await get_due(now)
    stats = {"due": len(due), "enqueued": 0, "failed": 0}
    for task in due:
        receipt = await LegacyAdmission()._admit_task_run(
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
