"""One private signed brief occurrence. No production table, CLI or external dispatch."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models import ActionAuditEvent, Job, Notification, NotificationDelivery, NotificationReceipt
from app.models.managers.job_manager import JobManager
from app.services.planner.legacy_migration import compatibility_writer
from app.services.social import brief_schedule as brief
from app.services.social.morning_brief import local_window
from scripts.rehearse_task_fence import _check_target
from tests.shared.legacy_enqueue import enqueue_legacy_job
from tests.shared.legacy_schedules import AgentTask


def _require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


async def _locked(db, task_id):
    await _check_target(db)
    tenant = current_tenant_id()
    if is_bypass() or type(tenant) is not int or tenant <= 0 or type(task_id) is not int or task_id <= 0:
        raise PermissionError("brief_scope_required")
    await JobManager.lock_source_admission(db, tenant)
    task = await db.scalar(select(AgentTask).filter_by(tenant_id=tenant, id=task_id).with_for_update())
    _require(task is not None and task.is_active, "active_brief_required")
    schedule = brief.schedule_for_task(task)
    _require(
        task.name == f"Morning social brief [{schedule.user_id}]"
        and not task.dry_run
        and task.trigger_config == {}
        and task.trigger_type is None
        and task.action_type is None
        and task.agent_scenario_id is None
        and task.rate_limit_per_hour is None
        and task.cooldown_seconds is None
        and task.launch_key is None
        and task.launch_job_id is None
        and task.launch_fingerprint is None,
        "modified_brief",
    )
    cursor = (
        await db.execute(
            text("SELECT * FROM t12_drill.brief_cursor WHERE tenant_id=:tenant AND task_id=:task FOR UPDATE"),
            {"tenant": tenant, "task": task_id},
        )
    ).one_or_none()
    if cursor is None:
        _require(task.next_run_at is not None, "missing_due")
    else:
        _require(task.next_run_at is None and cursor.token == task.payload["signed_config"], "brief_drift")
    original = task.next_run_at if cursor is None else cursor.original_due
    _require(brief.next_occurrence(schedule, after=original - timedelta(seconds=1)) == original, "invalid_brief_due")
    return task, schedule, cursor


async def _check_history(db, task, schedule, cursor):
    jobs = (await db.scalars(select(Job).filter_by(agent_task_id=task.id).with_for_update())).all()
    events = (
        await db.scalars(
            select(Notification)
            .filter_by(tenant_id=task.tenant_id, related_entity_type="social_morning_brief", related_entity_id=task.id)
            .with_for_update()
        )
    ).all()
    if cursor is None or cursor.job_id is None:
        _require(not jobs and not events and task.last_run_at is None, "fresh_brief_required")
        return

    _require(len(jobs) == 1 and jobs[0].id == cursor.job_id and jobs[0].status == "done", "drain_required")
    job = jobs[0]
    _require(
        job.tenant_id == task.tenant_id
        and job.job_type == "social.brief"
        and job.task_run_id is None
        and job.initiated_by_user_id is None
        and job.run_at >= cursor.original_due
        and job.payload.get("kind") == task.payload["kind"]
        and job.payload.get("signed_config") == cursor.token
        and job.payload.get("scheduled_for") == cursor.original_due.isoformat()
        and brief.verify_occurrence_token(
            job.payload.get("occurrence_token"),
            tenant_id=task.tenant_id,
            task_id=task.id,
            config_token=cursor.token,
            scheduled_for=cursor.original_due,
        )
        and cursor.due == brief.next_occurrence(schedule, after=job.run_at),
        "occurrence_mismatch",
    )
    audits = (
        await db.scalars(
            select(ActionAuditEvent).filter_by(tenant_id=task.tenant_id, job_id=job.id, action="scheduling.task_admit")
        )
    ).all()
    _require(
        len(audits) == 1
        and audits[0].actor_kind == "scheduler"
        and audits[0].outcome == "succeeded"
        and audits[0].resource_kind == "agent_task"
        and audits[0].resource_id == str(task.id),
        "missing_admission",
    )
    _require(
        len(events) == 1
        and isinstance(job.result, dict)
        and job.result.get("status") == "queued"
        and type(job.result.get("notification_id")) is int
        and job.result.get("notification_id") == events[0].id,
        "missing_brief",
    )
    event = events[0]
    start, end = local_window(cursor.original_due, schedule.timezone, schedule.days)
    recipients = (
        await db.scalars(select(NotificationReceipt.user_id).filter_by(notification_id=event.id).with_for_update())
    ).all()
    _require(
        recipients == [schedule.user_id]
        and event.dedup_key == brief.idempotency_key(schedule, start=start, end=end)
        and brief.report_window_from_message(event, task=task, user_id=schedule.user_id) == (start, end),
        "invalid_window_receipt",
    )
    deliveries = (
        await db.scalars(select(NotificationDelivery).filter_by(notification_id=event.id).with_for_update())
    ).all()
    if schedule.channel == "inbox":
        _require(not deliveries, "unexpected_delivery")
    else:
        _require(
            len(deliveries) == 1
            and deliveries[0].tenant_id == task.tenant_id
            and deliveries[0].user_id == schedule.user_id
            and deliveries[0].channel == schedule.channel
            and deliveries[0].state == "sent"
            and deliveries[0].sent_at is not None,
            "delivery_unconfirmed",
        )


async def transfer(task_id, *, reverse=False):
    """Keep the original signed identity active, with exactly one due-time writer."""
    async with async_session_maker() as db, db.begin():
        task, schedule, cursor = await _locked(db, task_id)
        brief.require_configuring_actor(schedule)
        _require((cursor is not None) is reverse, "wrong_owner")
        await _check_history(db, task, schedule, cursor)
        if reverse:
            await db.execute(text("DELETE FROM t12_drill.brief_cursor WHERE task_id=:task"), {"task": task.id})
            due = cursor.due
            task.next_run_at = due
        else:
            due = task.next_run_at.astimezone(timezone.utc)
            task.next_run_at = None
            await db.flush()
            await db.execute(
                text(
                    "INSERT INTO t12_drill.brief_cursor (tenant_id,task_id,token,original_due,due) "
                    "VALUES (:tenant,:task,:token,:due,:due)"
                ),
                dict(tenant=task.tenant_id, task=task.id, token=task.payload["signed_config"], due=due),
            )
        await db.flush()
        await compatibility_writer.refresh_agent(db, task)
        return due


async def admit(task_id, observed_due):
    """Only the isolated cursor can enqueue the observed occurrence."""
    async with async_session_maker() as db, db.begin():
        task, schedule, cursor = await _locked(db, task_id)
        now = datetime.now(timezone.utc)
        if cursor is None or cursor.job_id is not None or cursor.due != observed_due or cursor.due > now:
            return None
        await _check_history(db, task, schedule, cursor)
        payload = {
            **task.payload,
            "scheduled_for": cursor.due.isoformat(),
            "occurrence_token": brief.occurrence_token(task.tenant_id, task.id, cursor.token, cursor.due),
        }
        job = await enqueue_legacy_job("social.brief", payload, agent_task_id=task.id, run_at=now, session=db)
        await ActionAuditEvent.objects.record_success(
            session=db,
            actor_kind="scheduler",
            actor_id="scheduler",
            action="scheduling.task_admit",
            resource_kind="agent_task",
            resource_id=task.id,
            job_id=job.id,
        )
        await db.execute(
            text("UPDATE t12_drill.brief_cursor SET job_id=:job, due=:due WHERE task_id=:task"),
            dict(job=job.id, due=brief.next_occurrence(schedule, after=now), task=task.id),
        )
        return job.id
