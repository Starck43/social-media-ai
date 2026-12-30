"""One-shot consent and prerequisites for a concrete linked task occurrence.

Planner writes serialize on the workspace lock. An activation holds no resources
and grants no rights. The only execution ledger is the original TaskRun and its
Job, including their existing retry, accounting and effects boundaries.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timezone

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select

from app.core.config import settings
from app.core.database import with_db_session
from app.core.permissions import get_current_user
from app.core.pii import decrypt_pii
from app.models.planner import Task, TaskDependency, TaskEffectReceipt, TaskRun, TaskTrigger
from app.models.planner.task_run import TaskActivation
from app.services.planner.canonical_tasks import task_service
from app.services.planner.dependencies import DECISIONS, dependency_service
from app.services.planner.tasks import PlannerConflict
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import TaskRunAdmissionError, authorize_task_run, validate_admissible_plan
from app.types import ActionType

SKIPS = {"branch_not_taken", "approval_denied"}
WAITING = {"approval_pending", "prerequisite_pending", "result_required", "predecessor_failed", "predecessor_partial"}
_LAUNCH_OPERATIONS = {"activate", "retry"}
_LAUNCH_REASONS = {"ready", *WAITING, *SKIPS}


async def linked(session, task):
    return bool(
        await session.scalar(
            select(TaskDependency.id)
            .where(TaskDependency.tenant_id == task.tenant_id, TaskDependency.successor_id == task.id)
            .limit(1)
        )
    )


async def activation_for(session, task):
    return await session.get(TaskActivation, (task.tenant_id, task.id), populate_existing=True)


@dataclass(frozen=True)
class Assessment:
    reason: str
    inputs: list[dict]


async def _success(session, tenant, item, assessments):
    """A manual completion cannot turn a failed, stale or partial run into success."""
    task = await session.scalar(select(Task).where(Task.tenant_id == tenant, Task.id == item.predecessor_id))
    if task is None:
        return "prerequisite_unavailable", None
    active = await activation_for(session, task)
    if task.paused_at is not None:
        return "prerequisite_pending", None
    if active and active.state == "cancelled":
        return "predecessor_cancelled", None
    if active and active.task_version != task.version:
        return "prerequisite_unavailable", None
    # Reassess under the join actor, even before a scheduled branch is due.
    # An excluded draft never needs to be activated just to satisfy a join.
    if active or await linked(session, task):
        if task.id not in assessments:
            assessments[task.id] = await assess(session, task, assessments=assessments)
        current = assessments[task.id]
        if current.reason in SKIPS and (not active or active.state in {"waiting", "skipped"}):
            return "branch_not_taken", None
        if current.reason != "ready":
            return current.reason if current.reason not in SKIPS else "prerequisite_unavailable", None
        if active is None:
            # A manual-only task can complete once all its own conditions hold.
            # An automated task always needs a run under the current activation.
            if item.state == "satisfied" and await execution_plan_service._revision(session, task) is None:
                return "ready", None
            return "prerequisite_pending", None
        if active.state != "admitted":
            return "prerequisite_pending", None
    statement = select(TaskRun).where(
        TaskRun.tenant_id == tenant, TaskRun.task_id == task.id, TaskRun.status != "skipped"
    )
    if active is not None:
        statement = statement.where(TaskRun.id == active.run_id)
    run = await session.scalar(statement.order_by(TaskRun.id.desc()).limit(1).execution_options(populate_existing=True))
    stored = await execution_plan_service._revision(session, task)
    if run is None:
        if stored is None and item.state == "satisfied":
            return "ready", None
        return "prerequisite_pending", None
    if not stored or run.revision != stored.revision or not run.admitted_inputs_encrypted:
        return "prerequisite_unavailable", None
    if active and (
        active.revision != run.revision
        or active.principal_id != run.principal_id
        or current.inputs != json.loads(decrypt_pii(run.admitted_inputs_encrypted)).get("prerequisites")
    ):
        return "prerequisite_unavailable", None
    return _receipt_outcome(run)


def _receipt_outcome(run):
    if run.status in {"failed", "unknown", "cancelled"}:
        return "predecessor_failed", None
    if run.status != "done":
        return "prerequisite_pending", None
    if (run.result or {}).get("coverage") != "complete":
        return "predecessor_partial", None
    if any(step.get("status") == "previewed" for step in (run.result or {}).get("steps", {}).values()):
        return "prerequisite_unavailable", None
    return "ready", run.id


async def preserve_completed_activation(session, task, previous_version):
    """Carry an existing success across the locked open-to-done transition only.

    Admission and worker checks still revalidate the original inputs under the
    join actor. A completion cannot repair consent invalidated by an earlier edit.
    """
    active = await activation_for(session, task)
    if (
        active is None
        or active.state != "admitted"
        or active.task_version != previous_version
        or active.principal_id is None
        or task.paused_at is not None
    ):
        return
    run = await session.scalar(
        select(TaskRun)
        .where(
            TaskRun.tenant_id == task.tenant_id,
            TaskRun.task_id == task.id,
            TaskRun.id == active.run_id,
            TaskRun.revision == active.revision,
            TaskRun.principal_id == active.principal_id,
            TaskRun.admitted_inputs_encrypted != "",
        )
        .execution_options(populate_existing=True)
    )
    if run is not None and _receipt_outcome(run)[0] == "ready":
        stored = await execution_plan_service._revision(session, task)
        if stored is not None and stored.revision == active.revision:
            active.task_version = task.version


async def assess(session, task, *, assessments=None):
    # T05 rejects cycles. Memoize shared ancestors of a multi-level join.
    if assessments is None:
        assessments = {}
    report = await dependency_service.inspect(task.id, session=session)
    if not report.requirements or any(item.state == "unavailable" for item in report.requirements):
        return Assessment("prerequisite_unavailable", [])
    inputs, waiting = [], []
    for item in report.requirements:
        if item.state == "skipped":
            # T05 uses "skipped" for both cancellation and a non-selected
            # rejected branch. Only a real opposing decision discounts a join.
            if (
                item.requires != "rejected"
                or await session.scalar(
                    select(Task.status).where(Task.tenant_id == task.tenant_id, Task.id == item.predecessor_id)
                )
                == "cancelled"
            ):
                return Assessment("predecessor_cancelled", [])
        if item.requires in DECISIONS and item.state in {"denied", "skipped"}:
            return Assessment("approval_denied" if item.state == "denied" else "branch_not_taken", [])
        entry = {"task_id": item.predecessor_id, "requires": item.requires}
        if item.requires == "success":
            reason, run_id = await _success(session, task.tenant_id, item, assessments)
            if reason == "branch_not_taken":
                continue
            if reason != "ready":
                waiting.append(reason)
            entry["run_id"] = run_id
        elif item.state == "pending":
            waiting.append("approval_pending" if item.requires in DECISIONS else "result_required")
        elif item.resolved:
            entry["pin"] = item.resolved.model_dump()
        inputs.append(entry)
    if not inputs:
        return Assessment("branch_not_taken", [])
    # A pending sibling cannot hide a cancelled or unavailable ancestor.
    for reason in waiting:
        if reason not in _LAUNCH_REASONS:
            return Assessment(reason, [])
    return Assessment(next(iter(waiting), "ready"), inputs)


async def require_prerequisites(session, task, *, scheduled, run=None, parent_id=None):
    """Called under the authenticated principal, both at admission and before effects."""
    if not await linked(session, task):
        if scheduled or parent_id is not None:
            active = await activation_for(session, task)
            if active and (active.scheduled or (parent_id is not None and active.run_id == parent_id)):
                raise TaskRunAdmissionError("activation_changed")
        if run and "prerequisites" in json.loads(decrypt_pii(run.admitted_inputs_encrypted)):
            raise TaskRunAdmissionError("activation_changed")
        return None
    activation = await activation_for(session, task)
    if activation is None:
        raise TaskRunAdmissionError("activation_required")
    if parent_id is not None:
        # The previous, settled batch is the only authority for the rest of
        # the same window. Compare the original inputs exactly as a worker does.
        run = await session.scalar(
            select(TaskRun).where(
                TaskRun.tenant_id == task.tenant_id,
                TaskRun.task_id == task.id,
                TaskRun.id == parent_id,
                TaskRun.principal_id == activation.principal_id,
                TaskRun.status.in_(("done", "failed")),
                TaskRun.admitted_inputs_encrypted != "",
            )
        )
        if run is None:
            raise TaskRunAdmissionError("activation_changed")
    if (
        task.paused_at is not None
        or activation.principal_id != get_current_user().id
        or activation.task_version != task.version
        or activation.scheduled != scheduled
        or activation.state != ("admitted" if run else "waiting")
        or activation.run_id != (run.id if run else None)
    ):
        raise TaskRunAdmissionError("activation_changed")
    stored = await execution_plan_service._revision(session, task)
    if stored is None or stored.revision != activation.revision or (run and run.revision != stored.revision):
        raise TaskRunAdmissionError("activation_changed")
    decision = await assess(session, task)
    if decision.reason != "ready":
        raise TaskRunAdmissionError(decision.reason)
    if run and decision.inputs != json.loads(decrypt_pii(run.admitted_inputs_encrypted)).get("prerequisites"):
        raise TaskRunAdmissionError("activation_changed")
    return activation, decision.inputs


async def _safe_retry(session, run):
    """A new Job is safe only for a refusal before any operation was started."""
    result = run.result or {}
    if (
        run.status != "failed"
        or not run.admitted_inputs_encrypted
        or run.checkpoint_encrypted
        or result.get("steps")
        or result.get("artifacts")
        or result.get("code") not in {"prerequisite_unavailable", "activation_changed"}
    ):
        return False
    return not await session.scalar(
        select(TaskEffectReceipt.id)
        .where(TaskEffectReceipt.tenant_id == run.tenant_id, TaskEffectReceipt.run_id == run.id)
        .limit(1)
    )


async def _status(session, task, active):
    if task.status in {"done", "cancelled"}:
        return "task_closed", ()
    if task.paused_at:
        return "task_paused", ()
    if active is None:
        return "activation_required", ("activate",)
    if active.state == "admitted":
        run = await session.scalar(
            select(TaskRun).where(
                TaskRun.tenant_id == task.tenant_id, TaskRun.task_id == task.id, TaskRun.id == active.run_id
            )
        )
        if run is None:
            return "prerequisite_unavailable", ()
        return run.status, ("retry",) if await _safe_retry(session, run) else ()
    if active.state == "cancelled":
        return active.reason, ()
    if active.task_version != task.version:
        return "activation_changed", ("retry", "cancel")
    if active.state == "waiting":
        return active.reason, ("pause", "cancel")
    if active.state in {"paused", "blocked"}:
        return active.reason, ("retry", "cancel")
    return active.reason, ()


async def _check_operation(session, task, operation):
    decision = await assess(session, task)
    if operation in _LAUNCH_OPERATIONS and decision.reason not in _LAUNCH_REASONS:
        raise PlannerConflict(decision.reason)
    return decision


def _signer():
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt="linked-task-activation-v1")


class TaskActivationService:
    @with_db_session
    async def status(self, task_id, *, session=None):
        identity = await task_service.action_actor(session, ActionType.VIEW)
        task = await task_service._task(session, task_id, identity)
        return await self.for_card(session, task, identity)

    async def for_card(self, session, task, identity):
        if not await linked(session, task):
            return None
        active = await activation_for(session, task)
        if not await task_service.can_run(session, task, identity) or (
            active and identity[1] not in (task.owner_user_id, active.principal_id)
        ):
            return {"reason": "run_denied", "operations": ()}
        if not await execution_plan_service._revision(session, task):
            return {"reason": "plan_required", "operations": ()}
        reason, operations = await _status(session, task, active)
        if _LAUNCH_OPERATIONS.intersection(operations):
            decision = await assess(session, task)
            if decision.reason not in _LAUNCH_REASONS:
                reason = decision.reason
                operations = tuple(op for op in operations if op not in _LAUNCH_OPERATIONS)
        elif active and active.scheduled and "pause" in operations and active.principal_id == identity[1]:
            # Show a decision made since the last poll even if cron is months away.
            reason = (await assess(session, task)).reason
            if reason in SKIPS:
                operations = ()
        return {"reason": reason, "operations": operations}

    async def _context(self, session, task_id, operation, *, lock):
        task = await authorize_task_run(session, task_id, lock=lock, member_channel="web")
        actor = get_current_user().id
        active = await activation_for(session, task)
        if active and actor not in (task.owner_user_id, active.principal_id):
            raise PermissionError("task_run_denied")
        stored = await execution_plan_service._revision(session, task)
        _, allowed = await _status(session, task, active)
        if not stored or operation not in allowed or not await linked(session, task):
            raise PlannerConflict("activation_changed")
        claims = [
            task.tenant_id,
            actor,
            task.id,
            task.version,
            stored.revision,
            operation,
            active.state if active else None,
            active.run_id if active else None,
        ]
        return task, stored, active, claims

    @with_db_session
    async def preview(self, task_id, operation, *, session=None):
        task, stored, _, claims = await self._context(session, task_id, operation, lock=False)
        decision = await _check_operation(session, task, operation)
        return {
            "confirmation": _signer().dumps(claims),
            "revision": stored.revision,
            "scheduled": stored.scheduled_principal_id is not None,
            "reason": decision.reason,
        }

    @with_db_session
    async def confirm(self, task_id, operation, confirmation, *, session=None):
        from app.services.task_run_triggers import _deactivate, task_trigger_service

        try:
            supplied = _signer().loads(confirmation, max_age=900)
        except (BadData, TypeError):
            raise PlannerConflict("activation_preview_required") from None
        task, stored, active, claims = await self._context(session, task_id, operation, lock=True)
        if claims != supplied:
            raise PlannerConflict("activation_changed")
        # Recheck under the planner lock before changing even an existing schedule.
        if operation in _LAUNCH_OPERATIONS:
            decision = await _check_operation(session, task, operation)
        trigger = await session.scalar(
            select(TaskTrigger)
            .where(TaskTrigger.tenant_id == task.tenant_id, TaskTrigger.task_id == task.id)
            .with_for_update()
        )
        if trigger is not None:
            if trigger.enabled and get_current_user().id not in (task.owner_user_id, trigger.principal_id):
                raise PermissionError("scheduled_principal_unavailable")
            trigger.search_hold = None
            _deactivate(trigger)
            await session.flush()
        if operation in {"pause", "cancel"}:
            active.state = active.reason = "paused" if operation == "pause" else "cancelled"
        else:
            if await session.scalar(
                select(TaskRun.id)
                .where(
                    TaskRun.tenant_id == task.tenant_id,
                    TaskRun.task_id == task.id,
                    TaskRun.status.in_(("pending", "running", "unknown")),
                )
                .limit(1)
            ):
                raise PlannerConflict("active_run")
            admitted = await execution_plan_service.load_for_admission(task.id, stored.revision, session=session)
            validate_admissible_plan(admitted.plan)
            scheduled = admitted.plan.trigger.type == "schedule"
            if scheduled and decision.reason not in SKIPS:
                identity = await task_service.action_actor(session, ActionType.UPDATE, member_channel="web")
                await task_trigger_service._arm(session, identity, task, trigger, stored, datetime.now(timezone.utc))
            if active is None:
                active = TaskActivation(tenant_id=task.tenant_id, task_id=task.id)
                session.add(active)
            active.revision, active.principal_id = stored.revision, get_current_user().id
            active.run_id, active.scheduled = None, scheduled
            active.state = "skipped" if decision.reason in SKIPS else "waiting"
            active.reason = decision.reason
        task.version += 1
        active.task_version = task.version
        await session.flush()
        return active.reason


activation_service = TaskActivationService()
