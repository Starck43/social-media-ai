"""Execute a canonical plan using the queue's acquired generation."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.pii import decrypt_pii, encrypt_pii
from app.core.tenant_context import current_tenant_id, is_bypass
from app.integrations.catalog.task_capabilities import Direction, ResourceKind
from app.integrations.task_resources import ScopedResource, resolve_task_resource
from app.jobs.claim_outcomes import JobClaimLostError
from app.jobs.progress import current_claim
from app.models import Job, User
from app.models.managers.job_lifecycle import claimed_task_run
from app.models.managers.job_manager import JobManager
from app.models.planner.task_run import TaskRun
from app.services.execution_plan_contracts import (
    OPERATIONS,
    ExecutionPlan,
    ExecutionPlanError,
    binding_failure,
    parse_execution_plan,
)
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerUnavailable
from app.types import ActionType

JOB_TYPE = "task.execute"
MAX_CHECKPOINT_BYTES = 512 * 1024
logger = logging.getLogger(__name__)


class TaskStepRetry(RuntimeError):
    """A known rolled-back database transaction can retry on the same Run."""


class TaskStepUnavailable(RuntimeError):
    """A supported operation could not produce its bounded output."""

    def __init__(
        self,
        code: str,
        *,
        coverage: tuple[dict, ...] = (),
        provider: str | None = None,
        connection_id: int | None = None,
        authorization: bool = False,
    ) -> None:
        super().__init__(code)
        self.authorization = authorization
        self.coverage = tuple(coverage)
        self.provider, self.connection_id = provider, connection_id


class TaskRunStopped(RuntimeError):
    """An authorization or validation check stopped execution."""

    def __init__(self, code: str, *, auth_provider: str | None = None):
        super().__init__(code)
        self.auth_provider = auth_provider


def _bounded_step_error(error: BaseException) -> str:
    """Short persisted cause for a failed step: static codes only.

    Provider/permission denials in this codebase carry fixed lowercase codes
    as their message; anything else (free text could leak provider or
    customer data) collapses to the shared bounded error category.
    """
    raw = str(error).strip().lower()
    if raw and len(raw) <= 120 and all(char.islower() or char.isdigit() or char in "_:.-" for char in raw):
        return raw
    from app.utils.error_kinds import classify_error

    return classify_error(error)


@dataclass(frozen=True)
class StepContext:
    run_id: int
    tenant_id: int
    principal_id: int
    payer_user_id: int | None
    effective_at: datetime
    methodology: dict = field(repr=False)
    plan: ExecutionPlan = field(repr=False)
    job_id: int | None = None
    scheduled_task_id: int | None = None
    uncovered_at: datetime | None = None
    input_producers: dict[str, tuple[str, ...]] = field(default_factory=dict)
    disk_progress: dict | None = field(default=None, repr=False)
    disk_authorize: Callable | None = field(default=None, repr=False)
    disk_checkpoint: Callable | None = field(default=None, repr=False)


def _encrypted_checkpoint(data):
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode()) > MAX_CHECKPOINT_BYTES:
        raise TaskRunStopped("task_checkpoint_limit")
    return encrypt_pii(encoded)


def _record_evidence(result, step, evidence):
    result["evidence"] = {**result.get("evidence", {}), step.name: _encrypted_checkpoint(evidence)}


def validate_runtime_plan(plan: ExecutionPlan, *, check_discovery: bool = True) -> None:
    from app.services.task_run_operations import OPERATIONS

    if any(step.operation not in OPERATIONS for step in plan.steps):
        raise ExecutionPlanError("unsupported_execution_operation")
    if any(step.operation == "contacts.adopt_profiles" for step in plan.steps) and not getattr(
        settings, "CONTACT_PROFILE_SHARING_ENABLED", False
    ):
        raise ExecutionPlanError("sink_unavailable")
    if plan.legacy_effects is not None or (
        plan.effect_preview is not None and not settings.NATIVE_EFFECT_PREVIEW_ENABLED
    ):
        raise ExecutionPlanError("unsupported_execution_effects")
    if plan.effect_rehearsal is not None:
        from app.services.task_run_effect_claim import require_synthetic_effect

        require_synthetic_effect()
    for step in plan.steps:
        parameters = step.parameters or {}
        if check_discovery and step.operation == "web.search" and parameters.get("source") == "global_web":
            from app.services.web_research import WebResearchRefusal, web_research_service

            try:
                if web_research_service.deployment is None:
                    web_research_service.task_search_provider()
            except WebResearchRefusal as error:
                raise ExecutionPlanError(error.code) from None
        if (
            (step.operation == "social.digest" and any(parameters.values()))
            or (step.operation == "social.analyze" and parameters.get("result_hint"))
            or (step.operation in {"social.collect", "social.cached"} and parameters.get("goal"))
        ):
            raise ExecutionPlanError("unsupported_execution_parameters")


async def lock_run(session, tenant_id, run_id, job_id) -> TaskRun | None:
    if run_id is None:
        return None
    return await session.scalar(
        select(TaskRun)
        .where(TaskRun.tenant_id == tenant_id, TaskRun.id == run_id, TaskRun.job_id == job_id)
        .with_for_update()
    )


async def project_job_status(session, tenant_id, run_id, job_id, status, *, code=None):
    """Mirror a Job transition while the caller still owns its row lock."""
    run = await lock_run(session, tenant_id, run_id, job_id)
    if run is None:
        return
    run.status = status
    if code is not None and not (run.result or {}).get("code"):
        run.result = {**(run.result or {}), "code": code}
    if status == "done" and run.trigger_id and (run.result or {}).get("search_ready"):
        from app.services.task_search_recovery import record_coverage

        await record_coverage(session, run)
    if status in {"done", "failed", "cancelled", "unknown"}:
        if status != "done":
            from app.services.task_search_batches import interrupt

            await interrupt(session, run, cancelled=status == "cancelled")
        run.checkpoint_encrypted = None
        from app.services.task_run_history import compact_history

        try:
            if hasattr(session, "begin_nested"):
                async with session.begin_nested():
                    await compact_history(session, tenant_id, run.task_id)
            else:
                await compact_history(session, tenant_id, run.task_id)
        except Exception as error:  # noqa: BLE001 — housekeeping failure must never roll back terminal status
            logger.warning(
                "task_run_compact_history_failed task_id=%s run_id=%s error_type=%s",
                run.task_id,
                run.id,
                type(error).__name__,
            )


async def _locked_run(session, claim):
    if claim is None or claim.job_type != JOB_TYPE or current_tenant_id() != claim.tenant_id or is_bypass():
        raise PermissionError("task_claim_required")
    job = await session.scalar(
        select(Job).where(Job.status == "running", *JobManager._claim_predicates(Job, claim)).with_for_update()
    )
    if job is None:
        raise JobClaimLostError(claim)
    run = await claimed_task_run(session, job, claim)
    if run is None:
        raise JobClaimLostError(claim)
    return run


def _input_bindings(plan, step, outputs):
    # Walk only the upstream outputs this step consumes. Recheck each binding
    # against its producer's operation, including when a later step reuses it.
    upstream = {step.name}
    operations = {}
    for producer in reversed(plan.steps):
        if producer.name not in upstream:
            continue
        # Missing operation metadata must fail closed. None would request an
        # unrestricted connector-level lookup from resolve_task_resource.
        operation = getattr(producer, "operation", None) or ""
        for name in (step.bindings if step.name == producer.name else producer.bindings):
            operations.setdefault(name, set()).add(operation)
        upstream.update(name for names in producer.inputs.values() for name in names if name in outputs)
    return operations


async def _resolve_bindings(session, run, plan, step, outputs, *, resource_owner=None):
    operations = _input_bindings(plan, step, outputs)
    resources = []
    for binding in plan.bindings:
        if binding.name not in operations:
            continue
        selection = binding.selection()
        for operation in sorted(operations[binding.name]):
            resolved = await resolve_task_resource(
                session,
                tenant_id=run.tenant_id,
                actor_id=resource_owner or run.principal_id,
                capability_id=binding.capability,
                direction=Direction.READ,
                selection=selection,
                canonical_vk=True,
                operation=operation,
            )
            if not isinstance(resolved, ScopedResource):
                raise binding_failure(resolved, binding.capability, selection, error_type=TaskRunStopped)
        resources.append(resolved)
    if plan.social_plan is not None and any(
        item.operation.startswith("social.") and not item.bindings and not item.inputs for item in plan.steps
    ):
        from app.services.task_execution_plans import admitted_selection

        snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
        for item in snapshot["resources"]:
            raw = item["selection"]
            if raw["kind"] != ResourceKind.SOCIAL_SOURCE:
                continue
            selection = admitted_selection(raw)
            resolved = await resolve_task_resource(
                session,
                tenant_id=run.tenant_id,
                actor_id=resource_owner or run.principal_id,
                capability_id=item["capability_id"],
                direction=Direction.READ,
                selection=selection,
                canonical_vk=True,
            )
            if not isinstance(resolved, ScopedResource):
                raise binding_failure(resolved, item["capability_id"], selection, error_type=TaskRunStopped)
            resources.append(resolved)
    return tuple(resources)


async def _authorize_step(session, run, plan, step, outputs, search=None):
    from app.services.task_execution_plans import _active_scenarios, _permits, validate_plan_payer
    from app.services.task_run_admission import TaskRunAdmissionError, authorize_task_run
    from app.services.task_run_prerequisites import require_prerequisites

    user = await session.scalar(select(User).where(User.id == run.principal_id, User.is_active.is_(True)))
    if user is None:
        raise TaskRunStopped("task_authorization_lost")
    # A contact adoption step writes through F2 in this transaction. Acquire the
    # workspace write lock at its first authorization, before task/run/job or
    # account locks, never upgrade an already-held shared tenant lock.
    adoption_write = step.operation == "contacts.adopt_profiles" and not plan.dry_run
    with permission_scope(user):
        identity = await task_service._actor(
            session, ActionType.UPDATE if adoption_write else ActionType.VIEW, member_channel="web"
        )
    with permission_scope(user, member_grants=workspace_grants(identity[2])):
        if adoption_write:
            task = await authorize_task_run(session, run.task_id, lock=True, member_channel="web")
        else:
            task = await authorize_task_run(session, run.task_id, member_channel="web")
        if task.status in {"done", "cancelled"}:
            raise TaskRunStopped("task_authorization_lost")
        try:
            await require_prerequisites(session, task, scheduled=run.trigger_id is not None, run=run)
        except TaskRunAdmissionError as error:
            code = "activation_changed" if error.code == "activation_changed" else "prerequisite_unavailable"
            raise TaskRunStopped(code) from None
        if search:
            from app.services.task_search_recovery import worker_binding_current

            if not await worker_binding_current(session, run, task, search):
                raise TaskRunStopped("task_authorization_lost")
        await _active_scenarios(session, identity, plan)
        if step.operation.startswith(("social.", "web.")) and not _permits(identity, "source", ActionType.VIEW):
            raise TaskRunStopped("task_authorization_lost")
        if (
            step.operation.startswith(("social.", "web."))
            and OPERATIONS[step.operation].llm
            and not _permits(identity, "source", ActionType.ANALYZE)
        ):
            raise TaskRunStopped("task_authorization_lost")
        if step.operation == "social.digest" and not _permits(identity, "digestrun", ActionType.CREATE):
            raise TaskRunStopped("task_authorization_lost")
        if step.operation == "messages.triage" and not _permits(identity, "unifiedmessage", ActionType.VIEW):
            raise TaskRunStopped("task_authorization_lost")
        if step.operation == "contacts.adopt_profiles" and not all(
            _permits(identity, model, action)
            for model, action in (
                ("contact", ActionType.VIEW),
                ("contact", ActionType.UPDATE),
                ("unifiedmessage", ActionType.VIEW),
            )
        ):
            raise TaskRunStopped("task_authorization_lost")
        if step.operation == "crm.read":
            from app.services.task_parameters import parse_step_parameters

            crm_params = parse_step_parameters("crm.read", step.parameters)
            if crm_params.destination == "contact_core":
                needed = ActionType.VIEW if (crm_params.dry_run or plan.dry_run) else ActionType.CREATE
                if not _permits(identity, "contact", needed):
                    raise TaskRunStopped("task_authorization_lost")
        payer = await validate_plan_payer(session, plan, task.owner_user_id)
        if payer != run.payer_user_id:
            raise TaskRunStopped("payer_unavailable")
        from app.services.task_execution_plans import social_resource_scope
        from app.services.task_run_effect_preview import effect_preview_resources, lock_effect_preview_source

        async with social_resource_scope(session, task.owner_user_id, identity, plan) as resource_identity:
            with effect_preview_resources(plan):
                if plan.effect_preview is not None or plan.effect_rehearsal is not None:
                    # Existing actor/workspace/membership locks precede the
                    # lifecycle lock. This dry-run uses the same transaction through
                    # authorization, the local cache read and claimed checkpoint.
                    await lock_effect_preview_source(session, run.tenant_id, plan.bindings[0].resource_id)
                resources = await _resolve_bindings(
                    session, run, plan, step, outputs, resource_owner=resource_identity[1]
                )
                if step.operation in {"social.collect", "social.cached"}:
                    from app.services.task_execution_plans import validate_social_scope

                    await validate_social_scope(session, resource_identity, run.task_id, plan, step)
                if step.operation == "social.collect":
                    from app.services.social.vk_connections import check_canonical_read_access
                    from app.services.task_execution_plans import _step_vk_required_methods

                    methods = _step_vk_required_methods(step)
                    for resource in resources:
                        if (
                            resource.selection.vk_access is not None
                            and not (
                                await check_canonical_read_access(
                                    resource.selection.vk_access,
                                    tenant_id=run.tenant_id,
                                    actor_id=resource_identity[1],
                                    required_methods=methods,
                                )
                            ).allowed
                        ):
                            raise TaskRunStopped("resource_unavailable")
        required = None
        if step.operation.startswith("social.") and not plan.dry_run and plan.effect_rehearsal is None:
            from sqlalchemy.orm import selectinload

            from app.models import Source
            from app.services.collection.entitlement_policy import required_capabilities

            sources = list(
                await session.scalars(
                    select(Source)
                    .where(
                        Source.tenant_id == run.tenant_id,
                        Source.id.in_([r.selection.resource_id for r in resources]),
                    )
                    .options(selectinload(Source.platform))
                )
            )
            payload = {"task_plan": plan.social_plan} if plan.social_plan else {}
            if step.operation == "social.collect" and step.parameters is not None:
                from app.services.collection.intent import platform_collection

                payload["collection"] = platform_collection(step.parameters, "vk")
                if "search_platforms" in step.parameters and "vk" not in step.parameters["search_platforms"]:
                    # A local text filter has no VK search entitlement.
                    payload["collection"] = {**payload["collection"], "queries": []}
            required = await required_capabilities(session, payload, sources=sources)
        from app.services.social.vk_connections import fence_run_vk_renewal, run_vk_recheck_needed

        if run_vk_recheck_needed():
            from app.services.task_execution_plans import execution_plan_service

            # A changed current revision or queue generation during refresh is
            # not permission to continue the old approach against new bindings.
            live = await execution_plan_service._revision(session, task)
            if live is None or live.revision != run.revision:
                raise TaskRunStopped("plan_revision_unavailable")
            claim = current_claim()
            await _locked_run(session, claim)
            fence_run_vk_renewal(
                (run.tenant_id, run.id, live.revision, run.principal_id, step.name, tuple(resources)),
                will_execute=step.operation == "social.collect" and not plan.dry_run,
            )
    return user, identity, payer, resources, required


async def _perform_step(session, run, plan, methodology, step, outputs, search=None):
    from app.services.task_run_operations import OPERATIONS as runtime_operations

    try:
        # Authorization holds planner and connection row locks. Release them before
        # quota admission, provider billing or catalog refresh opens its own transaction.
        if (
            step.operation.startswith(("social.", "web.")) or step.operation in {"disk.list_folder", "crm.read"}
        ) and not plan.dry_run:
            from app.services.social.vk_connections import CanonicalVKRefreshPending, with_run_vk_renewal

            async def authorize():
                async with async_session_maker() as authorization, authorization.begin():
                    return await _authorize_step(authorization, run, plan, step, outputs, search)

            try:
                user, identity, payer, resources, required = await with_run_vk_renewal(authorize)
            except CanonicalVKRefreshPending:
                # No collection/paid dispatch started. Let the existing bounded
                # queue retry policy decide when the same job may run again.
                raise TaskStepRetry from None
        else:
            user, identity, payer, resources, required = await _authorize_step(
                session, run, plan, step, outputs, search
            )
        if plan.dry_run and plan.effect_preview is None:
            return None
        with permission_scope(user, member_grants=workspace_grants(identity[2])):
            if required is not None:
                from app.models.managers.entitlement_manager import EntitlementManager

                await EntitlementManager().admit_execution(required, job_id=run.job_id)
            from app.services.task_search_batches import current_batch

            batch = current_batch.get()
            if batch and step.operation.startswith("social."):
                batch.recheck = authorize
                await batch.check()
            producers = {port: tuple(name for name in names if name in outputs) for port, names in step.inputs.items()}
            inputs = {port: tuple(outputs[name] for name in names) for port, names in producers.items()}

            async def disk_authorize(page_session, binding, resource):
                # The reader holds the account lock here. Recheck the task, payer,
                # operation and admitted pin immediately before I/O and persistence.
                one_folder = step.model_copy(update={"bindings": (binding,)})
                again = await _authorize_step(page_session, run, plan, one_folder, outputs, search)
                if again[1] != identity or again[2] != payer or again[3] != (resource,):
                    raise TaskRunStopped("task_authorization_lost")

            async def disk_checkpoint(page_session, progress):
                current = await _locked_run(page_session, current_claim())
                current.checkpoint_encrypted = _encrypted_checkpoint({**outputs, "$disk": progress})
                result = dict(current.result or {})
                _record_evidence(result, step, progress["folders"])
                current.result = result

            context = StepContext(
                run.id,
                run.tenant_id,
                run.principal_id,
                run.payer_user_id,
                (
                    datetime.fromisoformat(batch.cursor["target"])
                    if batch and step.operation == "social.collect"
                    else run.effective_at
                ),
                methodology,
                plan,
                run.job_id,
                scheduled_task_id=run.task_id if search or batch else None,
                input_producers=producers,
                disk_progress=outputs.get("$disk"),
                disk_authorize=disk_authorize if step.operation == "disk.list_folder" else None,
                disk_checkpoint=disk_checkpoint if step.operation == "disk.list_folder" else None,
                uncovered_at=(
                    datetime.fromisoformat(batch.cursor["from"])
                    if batch
                    else datetime.fromisoformat(search["from"]) if search else None
                ),
            )
            from app.core.personal_catalog_context import catalog_execution_scope, without_catalog_access

            scope = catalog_execution_scope(payer) if payer is not None else without_catalog_access()
            with scope:
                operation = runtime_operations[step.operation]
                if step.operation == "social.collect" and not plan.dry_run:
                    from app.services.social.vk_connections import canonical_collection_renewal

                    async def recheck():
                        # No planner/User lock is held during collection. Never
                        # repeat a previous provider request or dispatch the step.
                        try:
                            again = await with_run_vk_renewal(authorize)
                        except CanonicalVKRefreshPending:
                            # Earlier pages may have been dispatched; do not
                            # retry the whole step after an outbound boundary.
                            raise TaskStepUnavailable("vk_refresh_pending") from None
                        if again[1] != identity or again[2] != payer or tuple(again[3]) != tuple(resources):
                            raise TaskRunStopped("task_authorization_lost")

                    pins = {
                        (run.tenant_id, resource.actor_id, pin.credential_id)
                        for resource in resources
                        if (pin := resource.selection.vk_access) is not None and pin.mode == "user"
                    }
                    search_sessions = (search.get("vk") or {}) if search is not None else None
                    if batch and not search and batch.cursor.get("vk"):
                        search_sessions = {key: {"subject": subject} for key, subject in batch.cursor["vk"].items()}
                    from app.services.task_execution_plans import social_resource_scope

                    owner_id = resources[0].actor_id if resources else run.principal_id
                    with canonical_collection_renewal(recheck, pins, search_sessions=search_sessions):
                        async with async_session_maker() as access_session:
                            async with social_resource_scope(access_session, owner_id, identity, plan):
                                # Never hold membership locks during a provider request.
                                await access_session.commit()
                                if batch:
                                    batch.recheck = recheck
                                    try:
                                        async with asyncio.timeout(batch.seconds()):
                                            return await operation(session, context, step, inputs, resources)
                                    except TimeoutError:
                                        batch.stop()
                                return await operation(session, context, step, inputs, resources)
                return await operation(session, context, step, inputs, resources)
    except (PermissionError, PlannerUnavailable):
        raise TaskRunStopped("task_authorization_lost") from None


def _snapshot(run, *, with_search=False):
    data = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
    plan = parse_execution_plan(json.dumps(data["plan"]))
    # Restoring a checkpoint does not require the discovery provider to remain
    # online after a completed search. The actual search always re-resolves it.
    validate_runtime_plan(plan, check_discovery=False)
    if with_search:
        return plan, data["methodology"], data.get("scheduled_search") if run.trigger_id else None
    return plan, data["methodology"]


async def _execute_step(claim, plan, methodology, step, search=None):
    if plan.effect_rehearsal is not None and not plan.dry_run:
        from app.services.task_run_effect_claim import run_synthetic_effect

        await run_synthetic_effect(claim)
        return
    # Persist paid-attempt intent before releasing the queue locks for provider I/O.
    # An ambiguous attempt must be reviewed instead of dispatched a second time.
    async with async_session_maker() as session, session.begin():
        run = await _locked_run(session, claim)
        state = (run.result or {}).get("steps", {}).get(step.name)
        if state is not None:
            if state.get("authorization"):
                raise TaskRunStopped("task_authorization_lost")
            if state.get("status") == "unavailable" and step.on_failure == "stop" and step.operation != "social.digest":
                raise TaskRunStopped("task_step_unavailable")
            if state.get("status") == "started" and step.operation != "social.digest":
                raise TaskRunStopped("task_step_outcome_requires_review")
            if state.get("status") == "started":
                steps = dict((run.result or {}).get("steps", {}))
                steps[step.name] = {"status": "unavailable", "error": "legacy_digest_outcome_requires_review"}
                run.result = {**(run.result or {}), "steps": steps}
            return
        outputs = json.loads(decrypt_pii(run.checkpoint_encrypted)) if run.checkpoint_encrypted else {}
        if not plan.dry_run:
            # Never dispatch (or mark paid intent) after losing a required output.
            # An optional producer can be absent only after a recorded failure.
            prior = (run.result or {}).get("steps", {})
            policies = {item.name: item.on_failure for item in plan.steps}
            for names in step.inputs.values():
                if not any(name in outputs for name in names):
                    raise TaskRunStopped("task_step_unavailable")
                for name in names:
                    status = prior.get(name, {}).get("status")
                    if name in outputs and status == "done":
                        continue
                    if name not in outputs and policies[name] == "continue_partial" and status == "unavailable":
                        continue
                    raise TaskRunStopped("task_step_outcome_requires_review")
            if step.operation == "disk.list_folder" and (
                (step.name in (run.result or {}).get("evidence", {})) != ("$disk" in outputs)
                or ("$disk" in outputs and outputs["$disk"].get("step") != step.name)
            ):
                raise TaskRunStopped("task_step_outcome_requires_review")
        if OPERATIONS[step.operation].llm and not plan.dry_run:
            steps = dict((run.result or {}).get("steps", {}))
            steps[step.name] = {"status": "started"}
            run.result = {**(run.result or {}), "steps": steps}

    async with async_session_maker() as session, session.begin():
        output = None
        try:
            async with session.begin_nested():
                output = await _perform_step(session, run, plan, methodology, step, outputs, search)
                if output is not None and plan.effect_preview is None:
                    outputs.pop("$disk", None)
                    outputs[step.name] = output.output
                    checkpoint = _encrypted_checkpoint(outputs)
        except Exception as error:
            from app.services.task_search_batches import current_batch

            if (
                (search or current_batch.get())
                and step.operation == "social.collect"
                and isinstance(error, TaskStepUnavailable)
            ):
                # A partial search cannot be billed or acknowledged as complete.
                raise
            legacy_digest = step.operation == "social.digest"
            if isinstance(error, (TaskRunStopped, PermissionError, ExecutionPlanError)) or (
                not legacy_digest and not isinstance(error, TaskStepUnavailable)
            ):
                raise
            detail = _bounded_step_error(error)
            failed_outcome = {"status": "unavailable", "error": detail}
            if isinstance(error, TaskStepUnavailable) and error.coverage:
                failed_outcome["sources"] = list(error.coverage)
            if isinstance(error, TaskStepUnavailable) and error.authorization:
                failed_outcome["authorization"] = True
            if not legacy_digest and (step.on_failure != "continue_partial" or error.authorization):
                # Persist the bounded cause (and any per-source coverage already
                # observed) before stopping, in its own transaction: the run UI
                # shows this detail instead of a bare "Ошибка", and a persistence
                # failure must never mask the stop.
                try:
                    async with async_session_maker() as persist, persist.begin():
                        current = await _locked_run(persist, claim)
                        steps = dict((current.result or {}).get("steps", {}))
                        steps[step.name] = failed_outcome
                        current.result = {**(current.result or {}), "steps": steps}
                except Exception:  # noqa: BLE001 — the stop below is the outcome
                    pass
                raise TaskRunStopped("task_step_unavailable") from None
            outcome = failed_outcome
        else:
            if plan.effect_preview is not None:
                from app.services.task_run_effect_preview import safe_effect_preview

                preview = safe_effect_preview(output.effect_preview) if output is not None else None
                if not settings.NATIVE_EFFECT_PREVIEW_ENABLED or preview is None:
                    raise TaskRunStopped("unsupported_execution_effects")
                # The progress card and bell feed can see this step's status,
                # but not source-derived counts without a dedicated authorized reader.
                outcome = {"status": "previewed", "effect_preview": preview}
            else:
                outcome = {"status": "previewed"} if output is None else {"status": "done", "count": output.count}
        # Fence the checkpoint and local writes with the same acquired generation.
        current = await _locked_run(session, claim)
        steps = dict((current.result or {}).get("steps", {}))
        steps[step.name] = outcome
        if output is not None and outcome["status"] == "done":
            current.checkpoint_encrypted = checkpoint
            if output.truncated:
                outcome["truncated"] = True
        elif step.operation == "disk.list_folder":
            outputs.pop("$disk", None)
            current.checkpoint_encrypted = _encrypted_checkpoint(outputs) if outputs else None
        result = {**(current.result or {}), "steps": steps}
        if output is not None and plan.effect_preview is None and output.evidence is not None:
            _record_evidence(result, step, output.evidence)
        if output is not None and plan.effect_preview is None and output.references:
            result["artifacts"] = {**result.get("artifacts", {}), step.name: list(output.references)}
        if output is not None and plan.effect_preview is None and output.coverage:
            outcome["sources"] = list(output.coverage)
        current.result = result


async def handle_task_run(_payload):
    """Use only the acquired Job and encrypted admitted inputs as authority."""
    from app.services.notifications.quotas import search_quota_alerts
    from app.services.task_search_batches import begin, current_batch, finish
    from app.services.task_search_recovery import is_social_search

    token = current_batch.set(None)
    batch = None
    claim = current_claim()
    search = None
    step = None
    try:
        async with async_session_maker() as session, session.begin():
            run = await _locked_run(session, claim)
            plan, methodology, search = _snapshot(run, with_search=True)
        if is_social_search(plan):
            batch = await begin(run, plan)
            current_batch.set(batch)
        for step in plan.steps:
            if batch and batch.reason in ("daily", "policy"):
                batch.stop(batch.reason)
            await _execute_step(claim, plan, methodology, step, search)
        async with async_session_maker() as session, session.begin():
            run = await _locked_run(session, claim)
            steps = run.result["steps"]
            if all(step["status"] == "unavailable" for step in steps.values()):
                raise TaskRunStopped("task_step_unavailable")
            partial = any(
                item["status"] == "unavailable"
                or item.get("truncated")
                or any(
                    (source.get("refresh") == "reader_required" or source.get("status") == "unavailable")
                    for source in item.get("sources", [])
                )
                for item in steps.values()
            )
            backlog = search and any(
                source.get("lane") == "scheduled_search" and source.get("status") == "pending"
                for item in steps.values()
                for source in item.get("sources", [])
            )
            coverage = "partial" if partial or backlog else "complete"
            run.result = {**run.result, "coverage": coverage}
            if search:
                from app.services.task_search_recovery import hold_failed_step

                if partial:
                    await hold_failed_step(session, run, plan, search, TaskRunStopped("task_step_unavailable"))
                else:
                    run.result["search_ready"] = [
                        item.name for item in plan.steps if item.operation == "social.collect"
                    ]
            await finish(session, run, batch, failed=partial)
        await search_quota_alerts(batch)
        return {"status": "previewed" if plan.dry_run else "done", "coverage": run.result["coverage"]}
    except (ExecutionPlanError, TaskRunStopped, TaskStepUnavailable) as error:
        async with async_session_maker() as session, session.begin():
            run = await _locked_run(session, claim)
            from app.services.task_run_outcomes import known_auth_provider

            failure = {"code": str(error)}
            if search and step is not None:
                from app.services.task_search_recovery import hold_failed_step

                await hold_failed_step(session, run, plan, search, error)
            if isinstance(error, TaskStepUnavailable):
                failure = {"code": "task_step_unavailable"}
                if search:
                    steps = dict((run.result or {}).get("steps", {}))
                    limited = str(error) == "social_collection_limit"
                    steps[step.name] = {
                        "status": "unavailable",
                        "error": "social_collection_limit" if limited else "social_collection_unavailable",
                    }
                    failure.update(steps=steps, coverage="partial")
            if provider := known_auth_provider(getattr(error, "auth_provider", None)):
                failure["auth_provider"] = provider
            run.result = {**(run.result or {}), **failure}
            if batch and str(error) == "social_collection_limit" and not batch.reason:
                batch.reason = "unknown"
            await finish(session, run, batch, failed=True, limited=str(error) == "social_collection_limit")
        await search_quota_alerts(batch)
        return {"status": "failed", "error": "task_execution_refused"}
    except DBAPIError as error:
        # PostgreSQL confirms these transactions could not have committed. The
        # bounded read adapters and local transaction need no effect replay.
        if getattr(error.orig, "sqlstate", None) in {"40001", "40P01"}:
            raise TaskStepRetry from None
        raise
    finally:
        current_batch.reset(token)
