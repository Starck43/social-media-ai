"""Configure and consume cron occurrences in the canonical task scheduler."""

import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import Date, and_, cast, func, or_, select

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker, with_db_session
from app.core.permissions import get_current_user, permission_scope
from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass
from app.models import Tenant, User
from app.models.planner import Task, TaskRun
from app.models.planner.task_run import TaskActivation, TaskTrigger
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_execution_plans import _permits, execution_plan_service
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service, validate_admissible_plan
from app.services.task_run_prerequisites import SKIPS, WAITING, activation_for, linked
from app.services.task_search_recovery import hold_search, is_scheduled_search, verified_reconnect
from app.tasks.cron import next_run_at
from app.types import ActionType

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TaskTriggerReceipt:
    task_id: int
    revision: int
    task_version: int
    trigger_id: int | None
    enabled: bool
    cron_expression: str | None
    timezone_name: str | None
    next_due_at: datetime | None


@dataclass(frozen=True)
class _DueTrigger:
    id: int
    task_id: int
    principal_id: int | None
    occurrence_at: datetime | None
    activation_version: int | None = None


def _next_occurrence(cron: str, zone: str, now: datetime) -> datetime:
    try:
        due = next_run_at(cron, zone, after=now)
    except (ValueError, KeyError, OverflowError):
        raise ExecutionPlanError("invalid_schedule") from None
    if due <= now:
        raise ExecutionPlanError("invalid_schedule")
    return due


def _deactivate(trigger: TaskTrigger) -> None:
    trigger.enabled = False
    trigger.next_due_at = None


def schedule_cutoff(task):
    """The task deadline is inclusive; an all-day deadline ends in its own timezone."""
    if task.due_at is not None:
        return task.due_at
    if task.due_date is not None:
        return datetime.combine(task.due_date + timedelta(days=1), time.min, ZoneInfo(task.timezone)) - timedelta(
            microseconds=1
        )
    return None


def exhausted_schedule():
    """SQL equivalent of next_due_at > schedule_cutoff, before page/scan limits."""
    return or_(
        and_(Task.due_at.is_not(None), TaskTrigger.next_due_at > Task.due_at),
        and_(
            Task.due_date.is_not(None),
            cast(func.timezone(Task.timezone, TaskTrigger.next_due_at), Date) > Task.due_date,
        ),
    )


async def finish_exhausted_schedule(session, task, trigger, now):
    active = await session.scalar(
        select(TaskRun.id)
        .where(
            TaskRun.tenant_id == task.tenant_id,
            TaskRun.task_id == task.id,
            TaskRun.status.in_(("pending", "running", "unknown")),
        )
        .limit(1)
    )
    if active is not None:
        return False
    _deactivate(trigger)
    task.status, task.completed_at = "done", now
    task.version += 1
    return True


class TaskTriggerService:
    async def _arm_schedule(self, session, identity, task, stored) -> tuple[str, str]:
        """The validated schedule of the published revision, under launch rules."""
        if not await task_service.can_run(session, task, identity):
            raise PermissionError("task_run_denied")
        if stored.scheduled_principal_id not in (identity[1], task.owner_user_id):
            raise PermissionError("scheduled_principal_unavailable")
        plan = (await execution_plan_service.load_for_admission(task.id, stored.revision, session=session)).plan
        validate_admissible_plan(plan)
        schedule = plan.trigger
        if schedule.type != "schedule" or not schedule.cron or not schedule.timezone:
            raise ExecutionPlanError("schedule_unavailable")
        return schedule.cron, schedule.timezone

    async def _arm(self, session, identity, task, trigger, stored, now) -> TaskTrigger:
        """Arm one trigger for the published revision; the caller owns the locks."""
        cron, zone = await self._arm_schedule(session, identity, task, stored)
        if trigger is None or not trigger.enabled or trigger.revision != stored.revision:
            due = _next_occurrence(cron, zone, now)
            cutoff = schedule_cutoff(task)
            if cutoff is not None and due > cutoff:
                raise ExecutionPlanError("schedule_deadline_elapsed")
            if trigger is None or not trigger.enabled:
                from app.services.tenancy.limits import require_schedule_capacity

                await require_schedule_capacity(session, task.tenant_id)
            if trigger is None:
                trigger = TaskTrigger(tenant_id=task.tenant_id, task_id=task.id)
                session.add(trigger)
            if trigger.revision != stored.revision or trigger.principal_id != identity[1]:
                trigger.search_from = None
            trigger.search_hold = None
            trigger.revision = stored.revision
            trigger.principal_id = identity[1]
            trigger.cron_expression = cron
            trigger.timezone_name = zone
            trigger.enabled = True
            trigger.next_due_at = due
            task.version += 1
        if task.status != "in_progress":
            task.status = "in_progress"
            task.version += 1
        return trigger

    @with_db_session
    async def configure(
        self,
        task_id: int,
        *,
        revision: int,
        expected_version: int,
        enabled: bool,
        session=None,
    ) -> TaskTriggerReceipt:
        """Arm the exact published schedule or turn it off without launching work."""
        if type(enabled) is not bool or type(revision) is not int or revision < 1:
            raise ExecutionPlanError("invalid_schedule")
        identity = await task_service._actor(session, ActionType.UPDATE, member_channel="web")
        if not _permits(identity, "plannertask", ActionType.UPDATE):
            raise PermissionError("task_update_denied")
        task = await task_service.execution_task(session, task_id, identity, lock=True)
        task_service._editable(task, expected_version)
        stored = await execution_plan_service._revision(session, task)
        if stored is None or stored.revision != revision:
            raise ExecutionPlanError("plan_revision_unavailable")

        trigger = await session.scalar(
            select(TaskTrigger)
            .where(TaskTrigger.tenant_id == task.tenant_id, TaskTrigger.task_id == task.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if task.owner_user_id != identity[1] and trigger and trigger.enabled and trigger.principal_id != identity[1]:
            raise PermissionError("scheduled_principal_unavailable")
        # Pause is authoritative even when a caller republishes or explicitly configures a plan.
        # Editor saves and ordinary schedule toggles never enroll a linked task.
        # Only the separate activation confirmation may arm its first occurrence.
        enabled = enabled and task.paused_at is None and not await linked(session, task)
        if enabled:
            # Only a new explicit schedule on a now-unlinked task transfers
            # ownership of its old one-shot cursor back to normal cron.
            active = await activation_for(session, task)
            if active and active.scheduled:
                if trigger is not None:
                    _deactivate(trigger)
                    trigger.search_hold = trigger.search_from = None
                    await session.flush()
                active.scheduled = False
            trigger = await self._arm(session, identity, task, trigger, stored, datetime.now(timezone.utc))
        elif trigger is not None and (trigger.enabled or trigger.search_hold):
            trigger.search_hold = None
            _deactivate(trigger)
            task.version += 1
        await session.flush()
        return TaskTriggerReceipt(
            task.id,
            revision,
            task.version,
            trigger.id if trigger else None,
            bool(trigger and trigger.enabled),
            trigger.cron_expression if trigger and trigger.revision == revision else None,
            trigger.timezone_name if trigger and trigger.revision == revision else None,
            trigger.next_due_at if trigger else None,
        )

    async def tick(self, tenant_id: int, now: datetime) -> dict[str, int]:
        """Process due canonical triggers for one workspace without an ambient actor."""
        if (
            is_bypass()
            or type(tenant_id) is not int
            or tenant_id <= 0
            or current_tenant_id() != tenant_id
            or get_current_user() is not None
        ):
            raise TenantContextError("Canonical scheduling requires a normal workspace and no actor")
        if now.utcoffset() is None:
            raise ValueError("Canonical scheduling requires an aware timestamp")

        from app.services.task_search_batches import advance_automatic

        await advance_automatic(tenant_id, now)
        async with async_session_maker() as session:
            rows = await session.execute(
                select(TaskTrigger.id, TaskTrigger.task_id, TaskTrigger.principal_id, TaskTrigger.next_due_at)
                .join(Task, and_(Task.tenant_id == TaskTrigger.tenant_id, Task.id == TaskTrigger.task_id))
                .where(
                    TaskTrigger.tenant_id == tenant_id,
                    or_(
                        and_(TaskTrigger.enabled.is_(True), or_(TaskTrigger.next_due_at <= now, exhausted_schedule())),
                        TaskTrigger.search_hold["reason"].as_string() == "reconnect",
                    ),
                )
                .order_by(TaskTrigger.next_due_at, TaskTrigger.id)
            )
            due = [_DueTrigger(*row) for row in rows]
            waiting = await session.execute(
                select(TaskActivation.task_id, TaskActivation.principal_id, TaskActivation.task_version)
                .where(
                    TaskActivation.tenant_id == tenant_id,
                    TaskActivation.state == "waiting",
                    TaskActivation.scheduled.is_(False),
                )
                .order_by(TaskActivation.task_id)
            )
            due.extend(_DueTrigger(task, task, actor, None, version) for task, actor, version in waiting)

        stats = {"due": len(due), "enqueued": 0, "failed": 0}
        from app.services.social.vk_connections import CanonicalVKRefreshPending, with_run_vk_renewal

        async def consume(observed):
            async with async_session_maker() as session, session.begin():
                return await self._consume(session, tenant_id, observed, now)

        for observed in due:
            try:
                outcome = await with_run_vk_renewal(lambda: consume(observed), wait_for_peer=False)
                if outcome in {"enqueued", "failed"}:
                    stats[outcome] += 1
            except CanonicalVKRefreshPending:
                # No cursor advance, receipt, HTTP replay or failure log. The
                # next normal tick re-reads the exact original due occurrence.
                continue
            except Exception as exc:
                # Keep unexpected failures retryable without exposing provider or plan details.
                logger.error(
                    "canonical_trigger_error tenant_id=%s trigger_id=%s error_type=%s",
                    tenant_id,
                    observed.id,
                    type(exc).__name__,
                )
                stats["failed"] += 1
        from app.services.task_run_history import compact_tenant_history

        async with async_session_maker() as session, session.begin():
            await compact_tenant_history(session, tenant_id)
        return stats

    @staticmethod
    def _hold(activation, error, trigger=None):
        reason = str(error)
        if reason in WAITING or reason in {"active_run", "source_busy"}:
            activation.reason = reason
            return None
        if trigger is not None:
            _deactivate(trigger)
        if activation.run_id is not None:
            # Never replace an admitted receipt with a pre-admission refusal.
            activation.reason = "activation_changed"
            return "failed"
        if reason in SKIPS:
            activation.state, activation.reason = "skipped", reason
            return None
        activation.state = "blocked"
        activation.reason = (
            reason
            if reason
            in {
                "activation_changed",
                "predecessor_cancelled",
                "prerequisite_unavailable",
                "payer_unavailable",
                "payer_consent_required",
                "resource_unavailable",
                "reauth_required",
            }
            else "task_authorization_lost"
        )
        return "failed"

    async def _consume_activation(self, session, task, observed, principal, identity):
        active = await activation_for(session, task)
        if (
            active is None
            or active.scheduled
            or active.state != "waiting"
            or active.task_version != observed.activation_version
            or active.principal_id != observed.principal_id
        ):
            return None
        if task.deleted_at or task.paused_at or task.version != active.task_version or not await linked(session, task):
            return self._hold(active, "activation_changed")
        if not identity:
            return self._hold(active, "task_authorization_lost")
        try:
            with permission_scope(principal, member_grants=workspace_grants(identity[2])):
                async with session.begin_nested():
                    receipt = await task_run_service.admit_manual(
                        task.id,
                        expected_revision=active.revision,
                        session=session,
                        request_key=f"linked-{task.tenant_id}-{task.id}-{active.task_version}",
                    )
                    if receipt.replayed:
                        raise TaskRunAdmissionError("request_key_conflict")
        except (TaskRunAdmissionError, ExecutionPlanError, PermissionError, PlannerUnavailable) as error:
            return self._hold(active, error)
        return "enqueued"

    async def _consume(self, session, tenant_id: int, observed: _DueTrigger, now: datetime) -> str | None:
        # Lock order matches task edits and admission: user, workspace, member,
        # role, task, trigger. The cursor is reread after locking the task.
        principal = None
        if observed.principal_id is not None:
            principal = await session.scalar(
                select(User)
                .where(User.id == observed.principal_id, User.is_active.is_(True))
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        workspace = await session.scalar(
            select(Tenant.id).where(Tenant.id == tenant_id, Tenant.is_active.is_(True)).with_for_update()
        )
        if workspace is None:
            return None

        identity = None
        if principal is not None:
            with permission_scope(principal):
                try:
                    identity = await task_service._actor(session, ActionType.VIEW, member_channel="web")
                except PermissionError:
                    pass

        task = await session.scalar(
            select(Task)
            .where(Task.tenant_id == tenant_id, Task.id == observed.task_id)
            .with_for_update(skip_locked=True)
        )
        if task is None:
            return None
        if observed.activation_version is not None:
            return await self._consume_activation(session, task, observed, principal, identity)
        trigger = await session.scalar(
            select(TaskTrigger)
            .where(
                TaskTrigger.tenant_id == tenant_id,
                TaskTrigger.id == observed.id,
                TaskTrigger.task_id == task.id,
                TaskTrigger.enabled.is_(observed.occurrence_at is not None),
                TaskTrigger.next_due_at == observed.occurrence_at,
                TaskTrigger.principal_id == observed.principal_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        recovering = observed.occurrence_at is None
        if trigger is None or (recovering and not trigger.search_hold):
            return None

        active = await activation_for(session, task)
        continuation_id = None
        if await linked(session, task):
            if active is None or not active.scheduled or active.state not in {"waiting", "admitted"}:
                _deactivate(trigger)
                trigger.search_hold = None
                return None
            if active.state == "admitted":
                from app.services.task_search_batches import latest

                # Keep the cursor alive only for the *same* bounded window.
                # A successful terminal run never grants a new cron occurrence.
                batch = await latest(session, task, active.revision)
                if batch and batch.run_id == active.run_id and batch.principal_id == active.principal_id:
                    if batch.status in {"pending", "running"}:
                        return None
                    if batch.status in {"slice", "approved"} or (
                        recovering and batch.status == "failure" and trigger.search_hold.get("run_id") == active.run_id
                    ):
                        continuation_id = active.run_id
                if continuation_id is None:
                    _deactivate(trigger)
                    return None
        elif active and active.scheduled:
            # Removing the last edge does not convert a one-shot activation
            # into a recurring schedule, even after its first admission.
            _deactivate(trigger)
            trigger.search_hold = None
            return None
        else:
            active = None

        stored = await execution_plan_service._revision(session, task)
        if (
            task.deleted_at is not None
            or task.status in {"done", "cancelled"}
            or task.paused_at is not None
            or stored is None
            or stored.revision != trigger.revision
            or not identity
            or stored.scheduled_principal_id not in (trigger.principal_id, task.owner_user_id)
        ):
            if active:
                return self._hold(active, "task_authorization_lost" if not identity else "activation_changed", trigger)
            if recovering:
                return None
            _deactivate(trigger)
            logger.info("canonical_trigger_deactivated tenant_id=%s trigger_id=%s", tenant_id, trigger.id)
            return "failed"

        from app.services.task_chat import _latest_definition

        plan, _ = _latest_definition(stored)
        search = is_scheduled_search(plan)
        occurrence = now if recovering else observed.occurrence_at
        cutoff = schedule_cutoff(task)
        reconnect = None
        if recovering:
            if not search or (cutoff is not None and now > cutoff):
                return None
            reconnect = await verified_reconnect(session, trigger, plan)
            if reconnect is None:
                return None
        if cutoff is not None and occurrence > cutoff:
            await finish_exhausted_schedule(session, task, trigger, now)
            return None
        if occurrence > now:
            return None
        if search:
            if (trigger.cron_expression, trigger.timezone_name) != (plan.trigger.cron, plan.trigger.timezone):
                return None
            # No synthetic overlap receipt or clock movement while the original
            # claim is active, or its effects still require reconciliation.
            if (
                await session.scalar(
                    select(TaskRun.id)
                    .where(
                        TaskRun.tenant_id == tenant_id,
                        TaskRun.task_id == task.id,
                        TaskRun.status.in_(("pending", "running", "unknown")),
                    )
                    .limit(1)
                )
                is not None
            ):
                return None

        try:
            following = _next_occurrence(trigger.cron_expression, trigger.timezone_name, now)
        except ExecutionPlanError:
            _deactivate(trigger)
            logger.warning("canonical_trigger_invalid tenant_id=%s trigger_id=%s", tenant_id, trigger.id)
            return "failed"

        try:
            async with session.begin_nested():
                if recovering:
                    from app.services.tenancy.limits import require_schedule_capacity

                    await require_schedule_capacity(session, task.tenant_id)
                    trigger.search_hold = None
                    trigger.enabled, trigger.next_due_at = True, occurrence
                    await session.flush()
                receipt = await task_run_service.admit_scheduled(
                    trigger,
                    occurrence_at=occurrence,
                    now=now,
                    session=session,
                    reconnect=reconnect,
                    continuation_id=continuation_id,
                )
                if recovering and (receipt.job_id is None or receipt.replayed):
                    raise TaskRunAdmissionError("occurrence_conflict")
        except (TaskRunAdmissionError, ExecutionPlanError, PermissionError, PlannerUnavailable) as error:
            if isinstance(error, TaskRunAdmissionError) and error.code == "source_busy":
                # A competing source job is temporary. Keep exactly this occurrence due.
                return None
            if recovering:
                # The savepoint restores both the hold and the prior cursor.
                return None
            if search and str(error) in {
                "resource_unavailable",
                "reauth_required",
                "reauthorization_required",
                "population_auth_required",
                "select_resource",
                "vk_access_connection_unavailable",
            }:
                await session.refresh(trigger)
                await hold_search(session, trigger, plan, occurrence, error)
                return "failed"
            if active:
                return self._hold(active, error, trigger)
            # A denied occurrence is not replayed on every poll. A restored
            # grant can be used at the next configured occurrence.
            trigger.next_due_at = following
            logger.info("canonical_trigger_admission_denied tenant_id=%s trigger_id=%s", tenant_id, trigger.id)
            return "failed"

        # Advance once for both a job and a durable skip due to overlap. After
        # downtime, consume the persisted occurrence and resume future fires.
        if active and not search:
            _deactivate(trigger)
        else:
            trigger.next_due_at = following
        if receipt.job_id is not None and not receipt.replayed:
            logger.info(
                "canonical_trigger_enqueued tenant_id=%s trigger_id=%s run_id=%s",
                tenant_id,
                trigger.id,
                receipt.run_id,
            )
            return "enqueued"
        return None


task_trigger_service = TaskTriggerService()
