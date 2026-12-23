"""Eligibility and optimistic snapshot for manual SQLAdmin queue operations."""

from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager

from app.jobs.claim_outcomes import JobClaim
from app.jobs.queue_diagnostics import _job_has_attention, _job_requires_review
from app.jobs.recovery_policy import CANCELLED_BEFORE_START_ERROR, outcome_unconfirmed
from app.jobs.replay_policy import REPLAYABLE_TYPES, can_replay


def operator_actions(job) -> tuple[str, ...]:
    """Fail closed for scheduled, unknown, canonical, uncertain or incomplete work."""
    if (
        job is None
        or type(job.initiated_by_user_id) is not int
        or job.initiated_by_user_id <= 0
        or job.task_run_id is not None
        or job.job_type not in REPLAYABLE_TYPES
        or not isinstance(job.payload, dict)
        or (job.result is not None and not isinstance(job.result, dict))
        or outcome_unconfirmed(job.error)
        or job.error == CANCELLED_BEFORE_START_ERROR
        or _job_requires_review(job)
        or _job_has_attention(job)
    ):
        return ()
    # Neither a canonical task receipt nor an old schedule should be changed
    # behind its owner's back. A manual source replay is detached by admission.
    if job.agent_task_id is not None:
        return ("replay",) if can_replay(job) else ()
    if job.status == "running":
        try:
            JobClaim.capture(job)
        except ValueError:
            return ()
        return ("cancel",)
    if job.status == "pending":
        if (
            type(job.attempts) is int
            and job.attempts == 0
            and not job.started_at
            and not job.locked_at
            and not job.finished_at
            and not job.error
            and job.llm_cost is None
            and "retry_of_job_id" not in job.payload
        ):
            return ("delete",)
        return ()
    if job.status not in {"done", "failed"}:
        return ()
    actions = ("replay",) if can_replay(job) else ()
    if job.llm_cost is None and "retry_of_job_id" not in job.payload:
        actions += ("delete",)
    return actions


def operator_stamp(job) -> str:
    """Bind the rendered approval to this row and generation, not a mutable heartbeat."""
    state = [
        job.id,
        job.tenant_id,
        job.initiated_by_user_id,
        job.job_type,
        job.agent_task_id,
        job.task_run_id,
        job.status,
        job.attempts,
        job.started_at,
        job.run_at,
        job.finished_at,
        job.payload,
    ]
    if job.status != "running":
        state.extend((job.updated_at, job.locked_at, job.error, job.result))
    return hashlib.sha256(json.dumps(state, default=str, sort_keys=True).encode()).hexdigest()


def allowed_now(job, operation: str, expected: str) -> bool:
    return operation in operator_actions(job) and operator_stamp(job) == expected


def permitted(operation: str) -> bool:
    """The console role AND the selected membership must grant both resource checks."""
    from app.core.permissions import get_current_user, has_permission
    from app.core.tenant_context import current_tenant_id, is_bypass
    from app.types import ActionType

    actor = get_current_user()
    tenant = current_tenant_id()
    if (
        actor is None
        or not actor.is_active
        or not actor.has_admin_access()
        or is_bypass()
        or type(tenant) is not int
        or tenant <= 0
    ):
        return False

    def granted(resource, action):
        return actor.has_perm_for(resource, action) and has_permission(actor, resource, action)

    if not granted("job", ActionType.VIEW):
        return False
    if operation == "view":
        return True
    if operation not in {"replay", "cancel", "delete"}:
        return False
    return granted("job", ActionType.DELETE if operation == "delete" else ActionType.UPDATE) and granted(
        "agenttask", ActionType.UPDATE if operation == "replay" else ActionType.DELETE
    )


@asynccontextmanager
async def verified_launch_contraction(session):
    """Witness empty launch references only inside this disposable DROP savepoint."""
    from sqlalchemy import text

    from app.core.config import settings
    from app.tasks.maintenance import check_guards

    point = session.get_nested_transaction()
    if (
        settings.DB_SCHEMA != "t12_drill"
        or point is None
        or verified_launch_contraction in session.info
        or not await session.scalar(
            text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''")
        )
    ):
        raise RuntimeError("private launch savepoint required")
    await session.execute(text("LOCK TABLE t12_drill.agent_tasks IN ACCESS EXCLUSIVE MODE"))
    if not await check_guards(session) or await session.scalar(
        text("SELECT EXISTS (SELECT FROM t12_drill.agent_tasks)")
    ):
        raise RuntimeError("expected empty schedule store")
    oid = await session.scalar(text("SELECT 't12_drill.agent_tasks'::regclass::oid"))
    session.info[verified_launch_contraction] = (point, oid)
    try:
        yield
    finally:
        session.info.pop(verified_launch_contraction, None)


async def _launches_excluded(session) -> bool:
    """The jobs FK check alone says nothing about the reverse launch_job_id."""
    from sqlalchemy import text

    from app.core.config import settings

    if settings.DB_SCHEMA != "t12_drill":
        return True
    witness = session.info.get(verified_launch_contraction)
    if witness is not None:
        point, oid = witness
        if point is session.get_nested_transaction() and point.is_active:
            # A renamed table has the same OID. The proof applies only to DROP.
            return not await session.scalar(text("SELECT EXISTS (SELECT FROM pg_class WHERE oid = :oid)"), {"oid": oid})
    if not await session.scalar(text("SELECT to_regclass('t101_hold.agent_tasks') IS NOT NULL")):
        return False
    # Keep the validated constraint and its original FK target through commit.
    await session.execute(text("LOCK TABLE t101_hold.agent_tasks IN ACCESS SHARE MODE"))
    return await session.scalar(text("""
        SELECT EXISTS (
            SELECT FROM pg_constraint
            WHERE conrelid = 't101_hold.agent_tasks'::regclass AND conname = 't101_no_launch'
              AND contype = 'c' AND convalidated AND pg_get_expr(conbin, conrelid) = '(launch_job_id IS NULL)'
        ) AND EXISTS (
            SELECT FROM pg_constraint
            WHERE conrelid = 't12_drill.jobs'::regclass AND conname = 'fk_jobs_agent_task'
              AND contype = 'f' AND convalidated AND confrelid = 't101_hold.agent_tasks'::regclass
        )
    """))


async def available_operations(session, job) -> tuple[str, ...]:
    """Reused before showing an action and inside the locked manager transaction."""
    from sqlalchemy import or_, select

    from app.core.tenant_context import current_tenant_id
    from app.models.audit.action_audit_event import ActionAuditEvent
    from app.models.planner import LegacyTaskId, TaskRun
    from app.models.scheduling.job import Job
    from app.models.scheduling.maintenance import MaintenanceSchedule
    from app.services.planner.legacy_migration import AGENT_NAMESPACE
    from app.tasks.maintenance import has_maintenance_schedules
    from app.tasks.schedule_storage import legacy_schedules_available

    if job is None or job.tenant_id != current_tenant_id():
        return ()
    actions = tuple(op for op in operator_actions(job) if permitted(op))
    if not actions:
        return ()

    def related(model, predicate):
        return select(1).select_from(model).where(model.tenant_id == job.tenant_id, predicate).exists()

    protected = [
        related(TaskRun, TaskRun.job_id == job.id),
        # A retained number can block a change, never grant execution rights.
        related(
            LegacyTaskId,
            (LegacyTaskId.legacy_namespace == AGENT_NAMESPACE)
            & (LegacyTaskId.details["retained_result"]["launch_job_id"].as_string() == str(job.id)),
        ),
        related(
            ActionAuditEvent,
            (ActionAuditEvent.job_id == job.id)
            & (ActionAuditEvent.action.in_(("scheduling.task_admit", "scheduling.maintenance_admit")))
            & (ActionAuditEvent.actor_kind.in_(("scheduler", "service"))),
        ),
    ]
    if await legacy_schedules_available(session):
        from app.models.scheduling.agent_task import AgentTask

        protected.append(related(AgentTask, AgentTask.launch_job_id == job.id))
    elif not await _launches_excluded(session):
        return ()
    if await has_maintenance_schedules(session):
        protected.append(related(MaintenanceSchedule, MaintenanceSchedule.last_job_id == job.id))
    if await session.scalar(select(or_(*protected))):
        return ()
    if "delete" in actions:
        from app.models.analysis.ai_analytics import AIAnalytics
        from app.models.billing.dispatch import PersonalLLMDispatch
        from app.models.collection.collection_lane_run import CollectionLaneRun
        from app.models.llm.llm_attempt import LLMAttempt
        from app.models.llm.llm_dispatch_receipt import LLMDispatchReceipt
        from app.models.tenancy.entitlement_usage import EntitlementUsage

        evidence = [
            related(model, model.job_id == job.id)
            for model in (
                EntitlementUsage,
                PersonalLLMDispatch,
                LLMAttempt,
                LLMDispatchReceipt,
                CollectionLaneRun,
                ActionAuditEvent,
            )
        ]
        evidence.append(related(AIAnalytics, AIAnalytics.producer_job_id == job.id))
        evidence.append(related(Job, Job.payload["retry_of_job_id"].as_string() == str(job.id)))
        if await session.scalar(select(or_(*evidence))):
            return tuple(op for op in actions if op != "delete")
    return actions


async def operator_admitted(session, job, operation: str, expected: str) -> bool:
    return allowed_now(job, operation, expected) and operation in await available_operations(session, job)
