"""Transactional admission for a published canonical Task revision."""

import json
import logging
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from functools import wraps
from hashlib import sha256
from itertools import islice

from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.core.database import with_db_session
from app.core.permissions import get_current_user, has_permission, permission_scope
from app.core.pii import PIIError, decrypt_pii, encrypt_pii
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models import Job, User
from app.models.planner import Task, TaskRun, TaskTrigger
from app.models.planner.execution_plan import TaskPlanRevision
from app.services.execution_plan_contracts import parse_execution_plan
from app.services.planner.canonical_tasks import task_service
from app.services.social.vk_connections import (
    CanonicalVKRefreshPending,
    fence_run_vk_renewal,
    run_vk_recheck_needed,
    with_run_vk_renewal,
)
from app.services.task_execution_plans import execution_plan_service
from app.types import ActionType

CANONICAL_JOB_TYPE = "task.execute"
ACTIVE_RUN_STATUSES = ("pending", "running")
MAX_RUN_ATTEMPTS = 3
logger = logging.getLogger(__name__)


class TaskRunAdmissionError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class TaskRunReceipt:
    run_id: int
    task_id: int
    revision: int
    job_id: int | None
    status: str
    result: dict | None
    replayed: bool


@dataclass(frozen=True)
class TaskPublicationReceipt:
    task_id: int
    revision: int
    task_version: int
    run: TaskRunReceipt


_STEP_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_RESULT_CODES = frozenset(
    {
        "task_authorization_lost",
        "task_cancelled",
        "prerequisite_unavailable",
        "activation_changed",
        "task_checkpoint_limit",
        "task_execution_failed",
        "task_execution_refused",
        "task_outcome_unknown",
        "task_step_unavailable",
        "task_step_outcome_requires_review",
        "unsupported_execution_operation",
        "unsupported_execution_effects",
        "invalid_execution_plan",
        "correspondence_scope_unavailable",
        "unsupported_capability",
        "read_only",
        "select_resource",
        "resource_unavailable",
        "reauth_required",
        "reauthorization_required",
        "installation_required",
    }
)


def _permitted_result(value):
    """Expose bounded progress only, never provider data or checkpoint contents."""
    if not isinstance(value, dict):
        return None
    result = {}
    if value.get("reason") == "active_run":
        result["reason"] = "active_run"
    coverage = value.get("coverage")
    if isinstance(coverage, str) and coverage in {"complete", "partial"}:
        result["coverage"] = coverage
    code = value.get("code")
    if isinstance(code, str):
        result["code"] = code if code in _RESULT_CODES else "task_execution_refused"
    raw_steps = value.get("steps")
    if isinstance(raw_steps, dict):
        steps = {}
        for name, item in islice(raw_steps.items(), 12):
            if not isinstance(name, str) or not _STEP_NAME.fullmatch(name) or not isinstance(item, dict):
                continue
            status = item.get("status")
            if not isinstance(status, str) or status not in {"done", "unavailable", "previewed"}:
                continue
            step = {"status": status}
            count = item.get("count")
            if type(count) is int and 0 <= count <= 1_000_000_000:
                step["count"] = count
            steps[name] = step
        if steps:
            result["steps"] = steps
    return result or None


def _receipt(run: TaskRun, *, replayed: bool = False) -> TaskRunReceipt:
    return TaskRunReceipt(
        run.id,
        run.task_id,
        run.revision,
        run.job_id,
        run.status,
        _permitted_result(run.result),
        replayed,
    )


def _digest(*values) -> str:
    return sha256(json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _plan_digest(plan) -> str:
    encoded = json.dumps(
        plan.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    return sha256(encoded.encode()).hexdigest()


def _request_key_digest(request_key: str) -> str:
    return _digest(request_key)


async def authorize_task_run(session, task_id: int, *, lock: bool = False, member_channel: str | None = None) -> Task:
    action = ActionType.UPDATE if lock else ActionType.VIEW
    identity = await task_service._actor(session, action, member_channel=member_channel)
    if ("plannertask", ActionType.UPDATE) not in workspace_grants(identity[2]) or not has_permission(
        get_current_user(), "plannertask", ActionType.UPDATE
    ):
        raise PermissionError("task_run_denied")
    return await task_service.execution_task(session, task_id, identity, lock=lock)


def validate_admissible_plan(plan):
    from app.services.task_parameters import plan_requires_paid_model
    from app.services.task_run_worker import validate_runtime_plan

    if plan_requires_paid_model(plan) and not plan.dry_run and not plan.pay_with_own_account:
        raise TaskRunAdmissionError("payer_unavailable")
    validate_runtime_plan(plan)


async def _insert_run(
    session,
    *,
    task,
    admitted,
    principal_id,
    effective_at,
    fingerprint,
    search=None,
    parent_id=None,
    automatic=False,
    prerequisites=None,
    **origin,
):
    if task.status in {"done", "cancelled"}:
        # Closure is the only way to end scheduled work; a closed task must not
        # admit another run, whether the request is manual or due.
        raise TaskRunAdmissionError("task_closed")
    from app.services.task_run_history import compact_history

    plan = admitted.plan
    validate_admissible_plan(plan)
    from app.services.task_contact_evidence import contact_reader_names
    from app.services.task_run_correspondence import account_scope

    contact_readers = contact_reader_names(plan)
    accounts = {}
    for step in plan.steps:
        if step.operation == "messages.read_connected":
            if step.name in contact_readers:
                accounts[step.name] = await account_scope(
                    session, task.tenant_id, principal_id, step, direct_mail_only=True
                )
            else:
                accounts[step.name] = await account_scope(session, task.tenant_id, principal_id, step)
        elif step.operation == "mail.read_headers":
            # The live header reader binds one mailbox: pin it under the same
            # snapshot key so result links and coverage are re-authorized per
            # account at read time, exactly like the saved-metadata reader.
            binding = next(binding for binding in plan.bindings if binding.name == step.bindings[0])
            selection = binding.selection()
            if selection.workspace_account is not None:
                accounts[step.name] = [{"id": selection.resource_id, "pin": selection.workspace_account.digest}]
    snapshot = {
        "correspondence_accounts": accounts,
        "plan": plan.model_dump(mode="json"),
        "methodology": json.loads(admitted.methodology_json),
        "resources": [asdict(resource) for resource in admitted.resources],
        "limits": {"max_attempts": MAX_RUN_ATTEMPTS},
    }
    if prerequisites is not None:
        snapshot["prerequisites"] = prerequisites[1]
    if search is not None:
        snapshot["scheduled_search"] = search
    encrypted = encrypt_pii(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    active_run_id = await session.scalar(
        select(TaskRun.id).where(
            TaskRun.tenant_id == task.tenant_id,
            TaskRun.task_id == task.id,
            TaskRun.status.in_(ACTIVE_RUN_STATUSES),
        )
    )
    if prerequisites is not None and active_run_id is not None:
        raise TaskRunAdmissionError("active_run")
    if (
        active_run_id is None
        and not plan.dry_run
        and any(step.operation in ("social.collect", "social.analyze") for step in plan.steps)
    ):
        # Both scheduler and manual admission hold the workspace write lock.
        # Check detached work before consuming a request key, due time or VK refresh.
        from app.models.managers.job_manager import JobManager
        from app.services.collection.staged_consumers import source_work

        requested = source_work(plan, snapshot)
        if requested and await JobManager.ordinary_sources_busy(session, task.tenant_id, set(requested)):
            raise TaskRunAdmissionError("source_busy")
    if run_vk_recheck_needed():
        from app.services.social.vk_access import parse_vk_selection

        live = [step for step in plan.steps if step.operation == "social.collect"]
        names = {name for step in live for name in step.bindings}
        pins = {
            selected.credential_id
            for binding in plan.bindings
            if binding.name in names
            and (selected := binding.selection().vk_access) is not None
            and selected.mode == "user"
        }
        if plan.social_plan and any(not step.bindings and not step.inputs for step in live):
            raw = plan.social_plan.get("vk_access")
            if raw and (selected := parse_vk_selection(raw)).mode == "user":
                pins.add(selected.credential_id)
        fence_run_vk_renewal(
            (
                task.tenant_id,
                task.id,
                admitted.reference.revision,
                principal_id,
                fingerprint,
                tuple(admitted.resources),
            ),
            will_execute=active_run_id is None and not plan.dry_run,
            eligible={(task.tenant_id, task.owner_user_id, pin) for pin in pins},
        )
    run = TaskRun(
        tenant_id=task.tenant_id,
        task_id=task.id,
        revision=admitted.reference.revision,
        principal_id=principal_id,
        payer_user_id=admitted.payer_user_id,
        status="skipped" if active_run_id is not None else "pending",
        result={"reason": "active_run"} if active_run_id is not None else None,
        admitted_inputs_encrypted=encrypted,
        effective_at=effective_at,
        fingerprint=fingerprint,
        **origin,
    )
    session.add(run)
    await session.flush()
    if active_run_id is None:
        from app.services.task_search_recovery import is_social_search

        if is_social_search(plan):
            from app.services.task_search_batches import register

            await register(session, task, run, plan, search, parent_id, automatic=automatic)
        elif parent_id is not None:
            raise TaskRunAdmissionError("search_waiting")
        if task.paused_at is None and task.status != "in_progress":
            task.status = "in_progress"
            task.version += 1
        job_payload = {}
        telegram_source_ids = sorted(
            {
                resource.selection.resource_id
                for resource in admitted.resources
                if resource.capability_id == "telegram.session.read"
            }
        )
        if telegram_source_ids:
            from app.services.social.telegram_queue_selection import _snapshot_queue_bindings

            job_payload = await _snapshot_queue_bindings(
                session,
                {"source_ids": telegram_source_ids},
                task.tenant_id,
            )
        job = Job(
            tenant_id=task.tenant_id,
            task_run_id=run.id,
            job_type=CANONICAL_JOB_TYPE,
            run_at=effective_at,
            payload=job_payload,
            initiated_by_user_id=principal_id,
            max_attempts=MAX_RUN_ATTEMPTS,
        )
        session.add(job)
        await session.flush()
        run.job_id = job.id
        if prerequisites is not None:
            activation, _ = prerequisites
            activation.state = activation.reason = "admitted"
            activation.task_version, activation.run_id = task.version, run.id
        await session.flush()
    if run.status == "skipped":
        try:
            if hasattr(session, "begin_nested"):
                async with session.begin_nested():
                    await compact_history(session, task.tenant_id, task.id)
            else:
                await compact_history(session, task.tenant_id, task.id)
        except Exception as error:  # noqa: BLE001 — housekeeping failure must never abort admission
            logger.warning(
                "task_run_compact_history_failed task_id=%s run_id=%s error_type=%s",
                task.id,
                run.id,
                type(error).__name__,
            )
    return _receipt(run)


async def _lock_run_pair(session, task, run_id, job, *, refusal):
    """Recheck both sides after the Job lock. Never overwrite a concurrently settled receipt."""
    run = await session.scalar(
        select(TaskRun)
        .where(TaskRun.id == run_id, TaskRun.tenant_id == task.tenant_id, TaskRun.task_id == task.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None or run.job_id != (job.id if job is not None else None):
        raise TaskRunAdmissionError(refusal)
    if job is not None and (
        job.job_type != CANONICAL_JOB_TYPE
        or job.agent_task_id is not None
        or job.task_run_id != run.id
        or job.initiated_by_user_id != run.principal_id
        or job.initiated_by_user_id is None
    ):
        raise TaskRunAdmissionError(refusal)
    return run


async def _supersede_waiting(session, task, run_id):
    """Hold task admission lock, then queue Job -> Run locks; never wait on a worker."""
    from app.jobs.recovery_policy import CANCELLED_BEFORE_START_ERROR
    from app.services.task_run_worker import project_job_status

    runs = list(
        await session.scalars(
            select(TaskRun).where(
                TaskRun.tenant_id == task.tenant_id,
                TaskRun.task_id == task.id,
                TaskRun.status.in_(("pending", "running", "unknown")),
            )
        )
    )
    if len(runs) != 1 or runs[0].id != run_id or runs[0].status != "pending":
        raise TaskRunAdmissionError("retry_unavailable")
    observed = runs[0]
    job = await session.scalar(
        select(Job)
        .where(
            Job.tenant_id == task.tenant_id,
            Job.id == observed.job_id,
            Job.task_run_id == run_id,
            Job.job_type == CANONICAL_JOB_TYPE,
            Job.status == "pending",
            Job.attempts == 0,
            Job.started_at.is_(None),
            Job.locked_at.is_(None),
            Job.finished_at.is_(None),
        )
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if job is None:
        raise TaskRunAdmissionError("retry_unavailable")
    run = await _lock_run_pair(session, task, run_id, job, refusal="retry_unavailable")
    if run.status != "pending" or run.checkpoint_encrypted or run.result:
        raise TaskRunAdmissionError("retry_requires_review")
    job.status, job.error, job.finished_at = "failed", CANCELLED_BEFORE_START_ERROR, datetime.now(timezone.utc)
    await project_job_status(session, task.tenant_id, run.id, job.id, "cancelled", code="task_cancelled")
    run.result = {**(run.result or {}), "reason": "superseded"}
    await session.flush()


def _owned_manual_renewal(method):
    @wraps(method)
    async def wrapped(*args, **kwargs):
        # A caller-owned transaction may have locks or uncommitted changes.
        # Never commit/release it on behalf of the caller or renew inside it.
        if kwargs.get("session") is not None:
            return await method(*args, **kwargs)
        try:
            return await with_run_vk_renewal(lambda: method(*args, **kwargs))
        except CanonicalVKRefreshPending:
            raise TaskRunAdmissionError("vk_refresh_pending") from None

    return wrapped


class TaskRunService:
    @with_db_session
    async def publish_and_admit_manual(
        self,
        task_id: int,
        *,
        expected_version: int,
        raw_json: str,
        request_key: str,
        session=None,
    ) -> TaskPublicationReceipt:
        """Save one plan revision and immediately admit its manual run atomically.

        The caller's one confirmation covers both effects. A commit failure rolls
        back the revision, bindings, version bump, run and job together; a replay
        of the same actor-bound key verifies the saved request and returns it.
        """
        if (
            not isinstance(request_key, str)
            or not 1 <= len(request_key) <= 128
            or not request_key.strip()
            or not request_key.isprintable()
        ):
            raise TaskRunAdmissionError("invalid_request_key")
        if type(expected_version) is not int or expected_version <= 0:
            raise TaskRunAdmissionError("invalid_revision")

        task = await authorize_task_run(session, task_id, lock=True)
        plan = parse_execution_plan(raw_json)
        plan_digest = _plan_digest(plan)
        actor_id = get_current_user().id
        key = _request_key_digest(request_key)
        existing = await session.scalar(
            select(TaskRun).where(
                TaskRun.tenant_id == task.tenant_id,
                TaskRun.manual_actor_id == actor_id,
                TaskRun.request_key == key,
            )
        )
        if existing is not None:
            return await self._replay_publication(
                session,
                task,
                existing,
                key=key,
                expected_version=expected_version,
                plan_digest=plan_digest,
            )
        from app.services.task_run_prerequisites import linked

        if await linked(session, task):
            raise TaskRunAdmissionError("activation_required")
        reference = await execution_plan_service.publish(
            task_id,
            expected_version,
            raw_json,
            session=session,
            require_runnable=True,
            revision_meta={
                "launch_request_key_digest": key,
                "launch_expected_version": expected_version,
                "launch_plan_digest": plan_digest,
                "launch_task_version": expected_version + 1,
            },
        )
        receipt = await self.admit_manual(
            task_id,
            expected_revision=reference.revision,
            request_key=request_key,
            session=session,
        )
        return TaskPublicationReceipt(
            task_id=reference.task_id,
            revision=reference.revision,
            task_version=reference.task_version,
            run=receipt,
        )

    async def _replay_publication(
        self,
        session,
        task: Task,
        existing: TaskRun,
        *,
        key: str,
        expected_version: int,
        plan_digest: str,
    ) -> TaskPublicationReceipt:
        if task.status in {"done", "cancelled"}:
            raise TaskRunAdmissionError("task_closed")
        stored = await session.scalar(
            select(TaskPlanRevision).where(
                TaskPlanRevision.tenant_id == task.tenant_id,
                TaskPlanRevision.task_id == task.id,
                TaskPlanRevision.revision == existing.revision,
            )
        )
        if stored is None or existing.fingerprint != _digest(task.id, existing.revision):
            raise TaskRunAdmissionError("request_key_conflict")
        try:
            definition = json.loads(decrypt_pii(stored.definition_encrypted))
        except (PIIError, TypeError, ValueError):
            raise TaskRunAdmissionError("request_key_conflict") from None
        meta = definition.get("revision_meta") if isinstance(definition, dict) else None
        published_version = meta.get("launch_task_version") if isinstance(meta, dict) else None
        if (
            not isinstance(meta, dict)
            or meta.get("launch_request_key_digest") != key
            or meta.get("launch_expected_version") != expected_version
            or meta.get("launch_plan_digest") != plan_digest
            or type(published_version) is not int
            or published_version <= 0
        ):
            raise TaskRunAdmissionError("request_key_conflict")
        return TaskPublicationReceipt(
            task_id=task.id,
            revision=existing.revision,
            task_version=published_version,
            run=_receipt(existing, replayed=True),
        )

    @_owned_manual_renewal
    @with_db_session
    async def admit_manual(
        self,
        task_id: int,
        *,
        expected_revision: int,
        request_key: str,
        replace_run_id: int | None = None,
        parent_id: int | None = None,
        automatic=False,
        session=None,
    ) -> TaskRunReceipt:
        if (
            not isinstance(request_key, str)
            or not 1 <= len(request_key) <= 128
            or not request_key.strip()
            or not request_key.isprintable()
        ):
            raise TaskRunAdmissionError("invalid_request_key")
        if type(expected_revision) is not int or expected_revision <= 0:
            raise TaskRunAdmissionError("invalid_revision")

        task = await authorize_task_run(session, task_id, lock=True)
        if task.status in {"done", "cancelled"}:
            raise TaskRunAdmissionError("task_closed")
        actor_id = get_current_user().id
        # The planner UPDATE identity check locks this workspace before locking
        # the task. This also serializes manual keys across different tasks.
        key = _digest(request_key)
        if replace_run_id is not None and (type(replace_run_id) is not int or replace_run_id <= 0):
            raise TaskRunAdmissionError("invalid_run")
        fingerprint = (
            _digest(task_id, expected_revision, replace_run_id)
            if replace_run_id is not None
            else _digest(task_id, expected_revision)
        )
        if parent_id is not None:
            fingerprint = _digest(fingerprint, parent_id)
        existing = await session.scalar(
            select(TaskRun).where(
                TaskRun.tenant_id == task.tenant_id,
                TaskRun.manual_actor_id == actor_id,
                TaskRun.request_key == key,
            )
        )
        if existing is not None:
            if existing.fingerprint != fingerprint:
                raise TaskRunAdmissionError("request_key_conflict")
            return _receipt(existing, replayed=True)
        from app.services.task_run_prerequisites import require_prerequisites

        prerequisites = await require_prerequisites(session, task, scheduled=False, parent_id=parent_id)
        admitted = await execution_plan_service.load_for_admission(task.id, expected_revision, session=session)
        if replace_run_id is not None:
            await _supersede_waiting(session, task, replace_run_id)
        return await _insert_run(
            session,
            task=task,
            admitted=admitted,
            principal_id=actor_id,
            prerequisites=prerequisites,
            effective_at=datetime.now(timezone.utc),
            fingerprint=fingerprint,
            manual_actor_id=actor_id,
            request_key=key,
            parent_id=parent_id,
            automatic=automatic,
        )

    @with_db_session
    async def cancel_run(self, task_id: int, run_id: int, *, session=None) -> TaskRunReceipt:
        """Cancel a live manual or scheduled TaskRun following Task -> Job -> TaskRun lock order."""
        if type(run_id) is not int or run_id <= 0:
            raise TaskRunAdmissionError("invalid_run")

        from app.jobs.recovery_policy import CANCELLED_BEFORE_START_ERROR, OPERATOR_CANCELLED_ERROR
        from app.services.task_run_worker import project_job_status

        task = await authorize_task_run(session, task_id, lock=True)
        observed = await session.scalar(
            select(TaskRun)
            .where(TaskRun.id == run_id, TaskRun.tenant_id == task.tenant_id, TaskRun.task_id == task.id)
            .execution_options(populate_existing=True)
        )
        if observed is None:
            raise TaskRunAdmissionError("run_unavailable")
        if observed.status == "cancelled":
            return _receipt(observed)
        if observed.status not in ACTIVE_RUN_STATUSES:
            raise TaskRunAdmissionError("run_not_active")
        job = None
        if observed.job_id is not None:
            job = await session.scalar(
                select(Job)
                .where(Job.tenant_id == task.tenant_id, Job.id == observed.job_id, Job.task_run_id == run_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if job is None:
                raise TaskRunAdmissionError("run_unavailable")
        run = await _lock_run_pair(session, task, run_id, job, refusal="run_unavailable")
        if run.status == "cancelled":
            return _receipt(run)
        if run.status not in ACTIVE_RUN_STATUSES or (job is not None and job.status != run.status):
            raise TaskRunAdmissionError("run_not_active")
        if job is not None:
            was_pending = job.status == "pending"
            job.status = "failed"
            job.error = CANCELLED_BEFORE_START_ERROR if was_pending else OPERATOR_CANCELLED_ERROR
            job.finished_at = datetime.now(timezone.utc)
            await project_job_status(session, task.tenant_id, run.id, job.id, "cancelled", code="task_cancelled")
        else:
            run.status = "cancelled"
            run.checkpoint_encrypted = None
            run.result = {**(run.result or {}), "code": "task_cancelled"}
        await session.flush()
        return _receipt(run)

    async def admit_scheduled(
        self,
        trigger: TaskTrigger,
        *,
        occurrence_at: datetime,
        now: datetime,
        session,
        reconnect=None,
        continuation_id=None,
    ) -> TaskRunReceipt:
        """Internal scheduler boundary. The scheduler also owns cursor updates in this transaction."""
        tenant_id = current_tenant_id()
        if get_current_user() is not None or is_bypass() or tenant_id != trigger.tenant_id:
            raise PermissionError("task_run_denied")
        principal = await session.scalar(
            select(User)
            .where(User.id == trigger.principal_id, User.is_active.is_(True))
            .execution_options(populate_existing=True)
        )
        if principal is None:
            raise PermissionError("scheduled_principal_unavailable")
        with permission_scope(principal):
            identity = await task_service._actor(session, ActionType.UPDATE, member_channel="web")
        with permission_scope(principal, member_grants=workspace_grants(identity[2])):
            task = await authorize_task_run(session, trigger.task_id, lock=True, member_channel="web")
        stored = await session.scalar(
            select(TaskTrigger)
            .where(TaskTrigger.tenant_id == tenant_id, TaskTrigger.id == trigger.id, TaskTrigger.task_id == task.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if stored is None or stored.principal_id != principal.id:
            raise PermissionError("scheduled_principal_unavailable")
        existing = await session.scalar(
            select(TaskRun).where(
                TaskRun.tenant_id == tenant_id,
                TaskRun.trigger_id == stored.id,
                TaskRun.occurrence_at == occurrence_at,
            )
        )
        fingerprint = _digest(
            task.id, stored.revision, principal.id, occurrence_at.astimezone(timezone.utc).isoformat()
        )
        if existing is not None:
            if existing.fingerprint != fingerprint:
                raise TaskRunAdmissionError("occurrence_conflict")
            return _receipt(existing, replayed=True)
        if (
            task.paused_at is not None
            or not stored.enabled
            or stored.next_due_at != occurrence_at
            or occurrence_at > now
        ):
            raise TaskRunAdmissionError("occurrence_unavailable")
        from app.services.task_run_prerequisites import require_prerequisites

        with permission_scope(principal, member_grants=workspace_grants(identity[2])):
            prerequisites = await require_prerequisites(session, task, scheduled=True, parent_id=continuation_id)
        admitted = await execution_plan_service.load_for_scheduled_admission(
            task.id, stored.revision, principal_id=principal.id, session=session
        )
        from app.services.task_search_recovery import is_scheduled_search, search_snapshot

        search = None
        effective_at = occurrence_at
        if is_scheduled_search(admitted.plan):
            from app.services.task_run_triggers import schedule_cutoff

            # A late poll may still admit the final eligible occurrence.
            # Its collection horizon cannot extend past the task deadline.
            cutoff = schedule_cutoff(task)
            if task.due_date is not None:
                # Collection uses an exclusive end. Include the last second of
                # the deadline day, stopping at the next local midnight.
                cutoff += timedelta(microseconds=1)
            effective_at = min(now, cutoff) if cutoff is not None else now
            search = await search_snapshot(
                session, stored, admitted.plan, occurrence_at, admission=True, reconnect=reconnect
            )
        elif reconnect is not None:
            raise TaskRunAdmissionError("occurrence_unavailable")
        return await _insert_run(
            session,
            task=task,
            admitted=admitted,
            principal_id=principal.id,
            prerequisites=prerequisites,
            effective_at=effective_at,
            search=search,
            parent_id=continuation_id,
            automatic=True,
            fingerprint=fingerprint,
            trigger_id=stored.id,
            occurrence_at=occurrence_at,
        )

    @with_db_session
    async def list_receipts(self, task_id: int, *, limit: int = 50, before_id: int | None = None, session=None):
        """Newest-first receipts for one visible task; same projection as a single read."""
        if (
            type(limit) is not int
            or not 1 <= limit <= 100
            or (before_id is not None and (type(before_id) is not int or before_id <= 0))
        ):
            raise TaskRunAdmissionError("invalid_page")
        identity = await task_service._actor(session, ActionType.VIEW)
        if not has_permission(get_current_user(), "plannertask", ActionType.VIEW):
            raise PermissionError("task_view_denied")
        task = await task_service._task(session, task_id, identity)
        query = select(TaskRun).where(
            TaskRun.tenant_id == task.tenant_id,
            TaskRun.task_id == task.id,
            TaskRun.admitted_inputs_encrypted != "",
        )
        if before_id is not None:
            query = query.where(TaskRun.id < before_id)
        rows = list(
            (
                await session.scalars(
                    query.order_by(TaskRun.id.desc()).limit(limit + 1).execution_options(populate_existing=True)
                )
            ).all()
        )
        return {
            "items": [_receipt(row) for row in rows[:limit]],
            "limit": limit,
            "next_before_id": rows[limit - 1].id if len(rows) > limit else None,
        }

    @with_db_session
    async def results(self, run_id: int, *, include_provenance: bool = False, session=None):
        from app.services.task_run_correspondence import visible_message_groups, visible_triage_results
        from app.services.task_run_results import visible_artifacts, visible_coverage

        identity = await task_service._actor(session, ActionType.VIEW)
        run = await session.scalar(select(TaskRun).where(TaskRun.id == run_id, TaskRun.tenant_id == identity[0]))
        if run is None:
            raise TaskRunAdmissionError("run_unavailable")
        task = await task_service._task(session, run.task_id, identity)
        shared = await task_service.shares_results(session, task, identity)
        if not run.admitted_inputs_encrypted:
            return {"run_id": run.id, "items": [], "sources": [], "expired": True}
        items = await visible_artifacts(session, run, identity, shared=shared) + await visible_message_groups(
            session, run, identity
        )
        payload = {
            "run_id": run.id,
            "items": items,
            "sources": await visible_coverage(session, run, identity),
        }
        if include_provenance:
            # Model tools retain their existing disclosure boundary.
            from app.services.task_run_results import visible_provenance

            payload["provenance"] = await visible_provenance(session, run, identity)
        has_triage = any(
            isinstance(ref, dict) and ref.get("kind") in {"triage_summary", "triage_thread"}
            for refs in (run.result or {}).get("artifacts", {}).values()
            if isinstance(refs, list)
            for ref in refs
        )
        if has_triage:
            triage = await visible_triage_results(session, run, identity)
            payload["triage"] = triage
            items.append(
                {
                    "kind": "triage_summary",
                    "scenario_id": triage["scenario_id"],
                    "counts_by_category": triage["counts_by_category"],
                    "total": len(triage["items"]),
                    "batch_size": triage.get("batch_size"),
                    "max_paid_calls": triage.get("max_paid_calls", 0),
                    "planned_threads": triage.get("planned_threads", 0),
                    "planned_calls": triage.get("planned_calls", 0),
                    "actual_calls": triage.get("actual_calls", 0),
                    "dry_run": bool(triage.get("dry_run", False)),
                    "persisted_body_cache": False,
                    "indexed_body": False,
                }
            )
            items.extend(triage["items"])
        has_crm = any(
            isinstance(ref, dict) and ref.get("kind") in {"crm_summary", "crm_connection_result"}
            for refs in (run.result or {}).get("artifacts", {}).values()
            if isinstance(refs, list)
            for ref in refs
        )
        if has_crm:
            from app.services.task_run_crm import visible_crm_results

            crm = await visible_crm_results(session, run, identity)
            payload["crm"] = crm
            if crm["summary"] is not None:
                items.append(crm["summary"])
            items.extend(crm["connections"])
        return payload

    @with_db_session
    async def get_receipt(self, run_id: int, *, session=None) -> TaskRunReceipt:
        if type(run_id) is not int or run_id <= 0:
            raise TaskRunAdmissionError("run_unavailable")
        identity = await task_service._actor(session, ActionType.VIEW)
        if not has_permission(get_current_user(), "plannertask", ActionType.VIEW):
            raise PermissionError("task_view_denied")
        run = await session.scalar(select(TaskRun).where(TaskRun.id == run_id, TaskRun.tenant_id == identity[0]))
        if run is None:
            raise TaskRunAdmissionError("run_unavailable")
        await task_service._task(session, run.task_id, identity)
        return _receipt(run)


task_run_service = TaskRunService()
