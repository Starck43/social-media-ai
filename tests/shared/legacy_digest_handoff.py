"""Private subscription cursor drill. Requires fixture-only columns and drained writers."""

from datetime import datetime, timezone

from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.models import DigestRun, DigestSubscription, DigestSubscriptionBatch, Job, Tenant
from app.models.audit.action_audit_event import ActionAuditEvent
from app.models.managers.job_manager import JobManager
from app.services.digest import subscriptions
from app.services.digest.checkpoints import load_checkpoint
from app.services.digest.delivery_outcomes import summarize_delivery
from app.services.digest.html_parts import SPLITTER_VERSION
from app.services.planner.canonical_tasks import task_service
from app.services.task_execution_plans import _permits
from app.tasks.cron import next_run_at, resolve_tz
from app.types import ActionType
from scripts.rehearse_task_fence import _check_target
from tests.shared.legacy_enqueue import enqueue_legacy_job
from tests.shared.legacy_schedules import AgentTask


def _require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


async def _locked(db, sid):
    await _check_target(db)
    tenant = subscriptions._tenant()
    _require(type(sid) is int and sid > 0, "invalid_subscription")
    await JobManager.lock_source_admission(db, tenant)
    sub = await db.scalar(select(DigestSubscription).filter_by(tenant_id=tenant, id=sid).with_for_update())
    _require(sub is not None and sub.is_active, "active_subscription_required")
    alias = await db.scalar(select(AgentTask).filter_by(tenant_id=tenant, id=sub.schedule_id).with_for_update())
    _require(
        alias is not None
        and alias.name == f"task-digest:{sub.task_id}"
        and alias.job_type == subscriptions.JOB_TYPE
        and alias.cron_expr == subscriptions.PRESETS[sub.period]
        and alias.payload == {}
        and alias.agent_scenario_id is None
        and alias.trigger_type is None
        and alias.action_type is None
        and alias.trigger_config == {}
        and not alias.dry_run
        and alias.launch_key is None
        and alias.launch_fingerprint is None
        and alias.launch_job_id is None
        and alias.rate_limit_per_hour is None
        and alias.cooldown_seconds is None,
        "schedule_mismatch",
    )
    cursor = (
        await db.execute(
            text(
                "SELECT s.drill_due, s.drill_job, a.drill_fenced FROM t12_drill.digest_subscriptions s "
                "JOIN t12_drill.agent_tasks a ON (a.tenant_id,a.id)=(s.tenant_id,s.schedule_id) "
                "WHERE s.tenant_id=:tenant AND s.id=:sid"
            ),
            {"tenant": tenant, "sid": sid},
        )
    ).one()
    if cursor.drill_fenced:
        _require(not alias.is_active and alias.next_run_at is None and cursor.drill_due is not None, "lost_fence")
    else:
        _require(alias.is_active and alias.next_run_at is not None and cursor[:2] == (None, None), "cursor_conflict")
    async with subscriptions._principal(db, sub):
        pass
    return sub, alias, cursor


async def _reconcile(db, sub, cursor):
    # Also validate retained jobs from before the first transfer, when
    # drill_job is still null. Manual or unaudited histories need separate review.
    jobs = (
        await db.scalars(select(Job).filter_by(agent_task_id=sub.schedule_id).order_by(Job.id).with_for_update())
    ).all()
    _require(all(job.status == "done" for job in jobs), "drain_required")
    if cursor.drill_job is not None:
        _require(jobs and jobs[-1].id == cursor.drill_job, "missing_job")
    batches = await db.scalars(
        select(DigestSubscriptionBatch).filter_by(tenant_id=sub.tenant_id, subscription_id=sub.id).with_for_update()
    )
    settled = {}
    for batch in batches:
        if batch.status == "skipped":
            _require(not batch.analysis_ids and batch.run_id is None and batch.generation is None, "invalid_skip")
        else:
            _require(batch.status == "sent" and batch.run_id is not None, "unresolved_batch")
            run = await db.scalar(
                select(DigestRun).filter_by(tenant_id=sub.tenant_id, id=batch.run_id).with_for_update()
            )
            _require(
                run is not None
                and run.status == "sent"
                and (run.period_start, run.period_end) == (batch.period_start, batch.period_end),
                "missing_receipt",
            )
            state = load_checkpoint(
                run.delivery_state,
                run_id=run.id,
                tenant_id=sub.tenant_id,
                generation=batch.generation,
                content=run.content,
                splitter=SPLITTER_VERSION,
            )
            _require(summarize_delivery(state)["status"] == "sent", "unconfirmed_delivery")
        settled[batch.id] = batch.status
    _require(not sub.last_error, "subscription_error")
    for job in jobs:
        _require(
            job.tenant_id == sub.tenant_id and job.job_type == subscriptions.JOB_TYPE and isinstance(job.result, dict),
            "missing_job",
        )
        events = (
            await db.scalars(
                select(ActionAuditEvent).filter_by(
                    tenant_id=sub.tenant_id, job_id=job.id, action="scheduling.task_admit"
                )
            )
        ).all()
        _require(
            job.initiated_by_user_id is None
            and job.task_run_id is None
            and len(events) == 1
            and events[0].actor_kind == "scheduler"
            and events[0].resource_kind == "agent_task"
            and events[0].resource_id == str(sub.schedule_id)
            and events[0].outcome == "succeeded",
            "missing_admission",
        )
        if job.id == cursor.drill_job:
            zone = resolve_tz(await db.get(Tenant, sub.tenant_id))
            _require(
                cursor.drill_due == next_run_at(subscriptions.PRESETS[sub.period], zone, after=job.run_at),
                "occurrence_mismatch",
            )
        batch_id = job.result.get("batch_id")
        _require(
            type(batch_id) is int and batch_id in settled and settled[batch_id] == job.result.get("status"),
            "receipt_mismatch",
        )


async def transfer(sid, *, reverse=False):
    """Move the actual next due, including any advancement since the switch."""
    async with async_session_maker() as db, db.begin():
        await _check_target(db)
        identity = await task_service._actor(db, ActionType.UPDATE, member_channel="web")
        if identity[2] != "owner" or not _permits(identity, "agenttask", ActionType.UPDATE):
            raise PermissionError("handoff_denied")
        sub, alias, cursor = await _locked(db, sid)
        _require(identity[:2] == (sub.tenant_id, sub.creator_id), "owner_required")
        _require(cursor.drill_fenced is reverse, "wrong_owner")
        await _reconcile(db, sub, cursor)
        due = cursor.drill_due if reverse else alias.next_run_at
        await db.execute(
            text(
                "UPDATE t12_drill.agent_tasks SET drill_fenced=:fenced, is_active=:active, next_run_at=:due "
                "WHERE id=:id AND tenant_id=:tenant"
            ),
            dict(fenced=not reverse, active=reverse, due=due if reverse else None, id=alias.id, tenant=sub.tenant_id),
        )
        await db.execute(
            text(
                "UPDATE t12_drill.digest_subscriptions SET drill_due=:due, drill_job=NULL "
                "WHERE id=:id AND tenant_id=:tenant"
            ),
            dict(due=None if reverse else due, id=sid, tenant=sub.tenant_id),
        )
        return due


async def admit(sid, observed_due):
    """Serialize competing ticks and commit the job, evidence and next due together."""
    async with async_session_maker() as db, db.begin():
        sub, alias, cursor = await _locked(db, sid)
        now = datetime.now(timezone.utc)
        if not cursor.drill_fenced or cursor.drill_due != observed_due or cursor.drill_due > now:
            return None
        await _reconcile(db, sub, cursor)
        zone = resolve_tz(await db.get(Tenant, sub.tenant_id))
        due = next_run_at(subscriptions.PRESETS[sub.period], zone, after=now)
        job = await enqueue_legacy_job(subscriptions.JOB_TYPE, agent_task_id=alias.id, run_at=now, session=db)
        await ActionAuditEvent.objects.record_success(
            session=db,
            actor_kind="scheduler",
            actor_id="scheduler",
            action="scheduling.task_admit",
            resource_kind="agent_task",
            resource_id=alias.id,
            job_id=job.id,
        )
        await db.execute(
            text(
                "UPDATE t12_drill.digest_subscriptions SET drill_due=:due, drill_job=:job "
                "WHERE id=:id AND tenant_id=:tenant"
            ),
            dict(due=due, job=job.id, id=sid, tenant=sub.tenant_id),
        )
        return job.id
