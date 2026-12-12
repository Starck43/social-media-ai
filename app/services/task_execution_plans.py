"""Permission-scoped publishing, preview and loading of execution revisions."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from sqlalchemy import or_, select

from app.core.access_catalog import workspace_grants
from app.core.database import with_db_session
from app.core.permissions import get_current_user, has_permission, permission_scope
from app.core.pii import decrypt_pii, encrypt_pii
from app.core.tenant_context import current_tenant_id, is_bypass
from app.integrations.catalog import task_capabilities
from app.integrations.catalog.task_capabilities import (
    Direction,
    PinKind,
    ResourceKind,
    dynamic_social_capabilities,
)
from app.integrations.task_resource_pins import TelegramGrantPin, VKCredentialPin, read_credential_pin
from app.integrations.task_resources import (
    ResolutionIssue,
    ResourceSelection,
    ScopedResource,
    resolve_task_resource,
)
from app.models import AgentScenario, Platform, Source, User
from app.models.planner.execution_plan import TaskPlanBinding, TaskPlanRevision
from app.services.ai.scenario_schema import compile_scenario_output
from app.services.collection.intent import COLLECTION_ERROR_TEXT, CollectionIntentError, parse_collection_intent
from app.services.execution_plan_contracts import (
    MAX_BINDINGS,
    OPERATIONS,
    ExecutionPlan,
    ExecutionPlanError,
    parse_execution_plan,
)
from app.services.planner.canonical_tasks import task_service
from app.services.social.connector_authorizations import AuthorizationUnavailable
from app.services.social.telegram_grant_access import source_grant_selection
from app.services.social.vk_connections import VKConnectionDenied, check_canonical_read_access
from app.services.social.vk_task_access import intent_required_methods, plan_required_methods, vk_mode_covers
from app.services.task_parameters import ParameterError, social_read_parameters
from app.services.task_plans import parse_task_plan
from app.types import ActionType

SCENARIO_FIELDS = (
    "id",
    "name",
    "task_type",
    "thinking_effort",
    "content_types",
    "analysis_types",
    "scope",
    "base_prompt",
    "media_overrides",
    "summary_prompt",
    "max_tokens",
    "text_llm_model_id",
    "image_llm_model_id",
    "video_llm_model_id",
    "llm_strategy",
)
MAX_REVISION_BYTES = 512 * 1024


@dataclass(frozen=True)
class PlanReference:
    task_id: int
    revision: int
    task_version: int


@dataclass(frozen=True)
class AdmissionPlan:
    """Internal only. Callers must not serialize this as a preview or tool result."""

    reference: PlanReference
    plan: ExecutionPlan = field(repr=False)
    methodology_json: str = field(repr=False)
    resources: tuple[ScopedResource, ...] = field(repr=False)
    payer_user_id: int | None = None


def _permits(identity, model, action):
    return (model, action) in workspace_grants(identity[2]) and has_permission(get_current_user(), model, action)


def _encode(data):
    try:
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ExecutionPlanError("invalid_execution_plan") from None
    if len(encoded.encode("utf-8")) > MAX_REVISION_BYTES:
        raise ExecutionPlanError("execution_plan_too_large")
    return encoded


async def _active_scenarios(session, identity, plan):
    ids = {step.scenario_id for step in plan.steps if step.scenario_id is not None}
    if not ids:
        return ()
    if not _permits(identity, "agentscenario", ActionType.VIEW):
        raise ExecutionPlanError("scenario_unavailable")
    rows = tuple(
        await session.scalars(
            select(AgentScenario)
            .where(AgentScenario.tenant_id == identity[0], AgentScenario.id.in_(ids), AgentScenario.is_active.is_(True))
            .order_by(AgentScenario.id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    )
    if len(rows) != len(ids):
        raise ExecutionPlanError("scenario_unavailable")
    return rows


def _pin_methodology(rows):
    snapshots = {}
    for scenario in rows:
        snapshot = {name: getattr(scenario, name) for name in SCENARIO_FIELDS}
        strategy = scenario.llm_strategy
        snapshot["llm_strategy"] = getattr(strategy, "value", strategy)
        try:
            snapshot["output_schema"] = compile_scenario_output(scenario).schema
        except ValueError:
            raise ExecutionPlanError("invalid_scenario_contract") from None
        snapshots[str(scenario.id)] = snapshot
    return {"renderer_version": 1, "scenarios": snapshots}


def _revision_definition(plan, scenarios):
    data = plan.model_dump(mode="json")
    parse_execution_plan(_encode(data))
    return _encode({"plan": data, "methodology": _pin_methodology(scenarios)})


def validate_authored_parameters(plan):
    """Apply authoring validation without reinterpreting previously stored revisions."""
    if any(step.operation == "social.digest" for step in plan.steps):
        raise ExecutionPlanError("legacy_digest_step_read_only")
    if plan.social_plan is not None:
        try:
            social_read_parameters(plan.social_plan)
        except ParameterError as error:
            raise ExecutionPlanError(error.code) from None


async def validate_plan_payer(session, plan, principal_id):
    """Resolve executing member as payer; enforce PersonalBillingAccount only when personal billing is enabled."""
    from app.core.config import settings
    from app.models import PersonalBillingAccount, User

    if not any(OPERATIONS[step.operation].llm for step in plan.steps) or plan.dry_run:
        return None
    if not settings.PERSONAL_BILLING_ENABLED:
        return principal_id
    from sqlalchemy.orm import selectinload

    actor = await session.scalar(select(User).where(User.id == principal_id).options(selectinload(User.role)))
    if actor is not None and getattr(actor, "is_superuser", False):
        return principal_id
    if not plan.pay_with_own_account:
        raise ExecutionPlanError("payer_consent_required")
    account = await session.scalar(
        select(PersonalBillingAccount).where(
            PersonalBillingAccount.user_id == principal_id,
            PersonalBillingAccount.is_active.is_(True),
            PersonalBillingAccount.configured_at.is_not(None),
        )
    )
    if account is None:
        raise ExecutionPlanError("payer_unavailable")
    return principal_id


def admitted_selection(raw):
    """Restore a secret-free selection from the encrypted admission snapshot."""
    return ResourceSelection(
        kind=ResourceKind(raw["kind"]),
        resource_id=raw["resource_id"],
        path=raw.get("path"),
        credential_pin=read_credential_pin(raw, admission=True),
    )


async def _resolve(session, identity, capability, selection):
    return await resolve_task_resource(
        session,
        tenant_id=identity[0],
        actor_id=identity[1],
        capability_id=capability,
        direction=Direction.READ,
        selection=selection,
        canonical_vk=True,
    )


async def _dynamic_sources(session, identity, social):
    """Resolve all-authorized scope before admitting work. Discovery never runs here."""
    if social.source_scope != "all":
        return ()
    catalog = dynamic_social_capabilities()
    if any(provider not in catalog for provider in social.platforms):
        raise ExecutionPlanError("unsupported_capability")
    platforms = {catalog[provider][1].platform_type: catalog[provider] for provider in social.platforms}
    candidates = await session.execute(
        select(Source, Platform.platform_type)
        .join(Platform)
        .where(
            Source.tenant_id == identity[0],
            Source.is_active.is_(True),
            Source.owner_task_id.is_(None),
            or_(Source.owner_user_id == identity[1], Source.owner_user_id.is_(None)),
            Platform.platform_type.in_(platforms),
            Platform.is_active.is_(True),
        )
        .order_by(Source.id)
        .limit(MAX_BINDINGS + 1)
        .execution_options(populate_existing=True)
    )
    candidates = candidates.all()
    if len(candidates) > MAX_BINDINGS:
        raise ExecutionPlanError("dynamic_scope_too_large")
    resources = []
    for source, platform in candidates:
        capability_id, capability = platforms[platform]
        if capability.pin_kind == PinKind.VK_CREDENTIAL and social.vk_access is not None:
            pin = VKCredentialPin(social.vk_access)
        elif capability.pin_kind == PinKind.GRANT:
            try:
                grant = source_grant_selection(source)
                if grant.owner_user_id != identity[1]:
                    continue
                pin = TelegramGrantPin(grant.grant_id, grant.authorization_revision)
            except (AuthorizationUnavailable, ValueError):
                continue
        else:
            continue
        selection = ResourceSelection(ResourceKind.SOCIAL_SOURCE, source.id, credential_pin=pin)
        resource = await _resolve(session, identity, capability_id, selection)
        if isinstance(resource, ScopedResource):
            resources.append(resource)
    if not resources:
        raise ExecutionPlanError("no_authorized_sources")
    return tuple(resources)


def _step_vk_required_methods(step) -> frozenset[str]:
    """VK methods one authored collect step will call, from its collection intent."""
    parameters = step.parameters or {}
    try:
        intent = parse_collection_intent({"collection": parameters.get("collection")})
    except CollectionIntentError as error:
        code = str(error)
        raise ExecutionPlanError(code if code in COLLECTION_ERROR_TEXT else "invalid_execution_plan") from None
    return intent_required_methods(intent)


def _binding_vk_required_methods(plan) -> dict[str, frozenset[str]]:
    """Required VK methods per binding name, unioned over the steps that use it."""
    required: dict[str, set[str]] = {}
    for step in plan.steps:
        if step.operation not in {"social.collect", "social.cached"}:
            continue
        methods = _step_vk_required_methods(step)
        for name in step.bindings:
            required.setdefault(name, set()).update(methods)
    return {name: frozenset(methods) for name, methods in required.items()}


async def _validate_resources(session, identity, plan):
    if any(step.operation == "messages.store_groups" for step in plan.steps) and not _permits(
        identity, "unifiedmessage", ActionType.CREATE
    ):
        raise ExecutionPlanError("sink_unavailable")
    if any(step.operation == "messages.triage" for step in plan.steps) and not _permits(
        identity, "unifiedmessage", ActionType.VIEW
    ):
        raise ExecutionPlanError("resource_unavailable")
    if any(step.operation == "social.digest" for step in plan.steps) and not _permits(
        identity, "digestrun", ActionType.CREATE
    ):
        raise ExecutionPlanError("sink_unavailable")
    for step in plan.steps:
        if step.operation == "messages.read_connected":
            from app.services.task_run_correspondence import account_scope

            if not _permits(identity, "unifiedmessage", ActionType.VIEW):
                raise ExecutionPlanError("resource_unavailable")
            await account_scope(session, identity[0], identity[1], step)
    resolved = []
    if any(step.operation.startswith("social.") for step in plan.steps):
        if not _permits(identity, "source", ActionType.VIEW):
            raise ExecutionPlanError("resource_unavailable")
        if any(OPERATIONS[step.operation].llm for step in plan.steps) and not _permits(
            identity, "source", ActionType.ANALYZE
        ):
            raise ExecutionPlanError("source_analysis_denied")
    if plan.social_plan is not None:
        if not _permits(identity, "source", ActionType.VIEW):
            raise ExecutionPlanError("resource_unavailable")
        if any(OPERATIONS[step.operation].llm for step in plan.steps) and not _permits(
            identity, "source", ActionType.ANALYZE
        ):
            raise ExecutionPlanError("source_analysis_denied")
        social = parse_task_plan(plan.social_plan)
        if social.source_scope == "discovery" and social.platforms != ("vk",):
            raise ExecutionPlanError("unsupported_discovery_route")
        if "vk" in social.platforms:
            if social.vk_access is None:
                raise ExecutionPlanError("select_resource")
            required = plan_required_methods(plan.social_plan)
            try:
                decision = await check_canonical_read_access(
                    social.vk_access,
                    tenant_id=identity[0],
                    actor_id=identity[1],
                    required_methods=required,
                )
            except VKConnectionDenied:
                raise ExecutionPlanError("resource_unavailable") from None
            if not decision.allowed:
                # A plan that needs personal-only methods (people/community
                # search) must not silently degrade to the service credential.
                if not vk_mode_covers(social.vk_access.mode, required):
                    raise ExecutionPlanError("population_auth_required") from None
                raise ExecutionPlanError("resource_unavailable")
        resolved.extend(await _dynamic_sources(session, identity, social))
    binding_methods = _binding_vk_required_methods(plan)
    for binding in plan.bindings:
        resource = await _resolve(session, identity, binding.capability, binding.selection())
        if isinstance(resource, ResolutionIssue):
            capability = task_capabilities.CAPABILITIES.get(binding.capability)
            if (
                resource == ResolutionIssue.REAUTH
                and capability is not None
                and capability.kind == ResourceKind.DISK_FOLDER
            ):
                raise ExecutionPlanError("reauthorization_required")
            raise ExecutionPlanError(resource.value)
        capability = task_capabilities.CAPABILITIES.get(binding.capability)
        pin = binding.selection().credential_pin
        if capability is not None and capability.provider == "vk" and isinstance(pin, VKCredentialPin):
            required = binding_methods.get(binding.name, frozenset())
            if required and not vk_mode_covers(pin.selection.mode, required):
                raise ExecutionPlanError("population_auth_required")
        resolved.append(resource)
    return tuple(resolved)


def _binding_values(binding):
    kind = task_capabilities.CAPABILITIES[binding.capability].kind
    return {
        "kind": kind.value,
        "source_id": binding.resource_id if kind == ResourceKind.SOCIAL_SOURCE else None,
        "connection_id": (
            binding.resource_id if kind in {ResourceKind.MAIL_FOLDER, ResourceKind.DISK_FOLDER} else None
        ),
    }


class ExecutionPlanService:
    @staticmethod
    async def _revision(session, task, revision=None):
        query = select(TaskPlanRevision).where(
            TaskPlanRevision.tenant_id == task.tenant_id, TaskPlanRevision.task_id == task.id
        )
        if revision is not None:
            query = query.where(TaskPlanRevision.revision == revision)
        return await session.scalar(
            query.order_by(TaskPlanRevision.revision.desc()).limit(1).execution_options(populate_existing=True)
        )

    @with_db_session
    async def preview(self, task_id: int, raw_json: str, session=None) -> dict:
        """Validate a draft without persisting it, scheduling anything or returning secrets."""
        identity = await task_service._actor(session, ActionType.VIEW)
        task = await task_service._task(session, task_id, identity)
        if not (
            _permits(identity, "plannertask", ActionType.UPDATE)
            and await task_service._can_edit(session, task, identity)
        ):
            raise PermissionError("task_update_denied")
        plan = parse_execution_plan(raw_json)
        validate_authored_parameters(plan)
        rows = await _active_scenarios(session, identity, plan)
        await _validate_resources(session, identity, plan)
        _revision_definition(plan, rows)
        from app.services.task_run_operations import OPERATIONS as runtime_operations

        unavailable = sorted({step.operation for step in plan.steps} - runtime_operations.keys())
        reasons = list(unavailable)
        from app.services.task_run_worker import validate_runtime_plan

        if not unavailable:
            try:
                validate_runtime_plan(plan)
            except ExecutionPlanError as error:
                reasons.append(str(error))
        try:
            await validate_plan_payer(session, plan, identity[1])
        except ExecutionPlanError as error:
            reasons.append(str(error))
        return {
            "runnable": not reasons,
            "unavailable_reasons": reasons,
            "unavailable_operations": unavailable,
            "payer_required": any(OPERATIONS[step.operation].llm for step in plan.steps),
            "bindings": [
                {"name": binding.name, "capability": binding.capability, "resource_id": binding.resource_id}
                for binding in plan.bindings
            ],
            "task_id": task.id,
            "task_version": task.version,
            "operations": [step.operation for step in plan.steps],
            "scheduled": plan.trigger.type == "schedule",
            "dry_run": plan.dry_run,
        }

    @with_db_session
    async def publish(
        self, task_id: int, expected_version: int, raw_json: str, session=None, *, require_runnable: bool = False
    ) -> PlanReference:
        identity = await task_service._actor(session, ActionType.UPDATE)
        if not _permits(identity, "plannertask", ActionType.UPDATE):
            raise PermissionError("task_update_denied")
        task = await task_service._task(session, task_id, identity, lock=True)
        if not await task_service._can_edit(session, task, identity):
            raise PermissionError("task_update_denied")
        task_service._editable(task, expected_version)
        plan = parse_execution_plan(raw_json)
        if require_runnable:
            from app.services.task_run_worker import validate_runtime_plan

            validate_authored_parameters(plan)
            validate_runtime_plan(plan)
        rows = await _active_scenarios(session, identity, plan)
        await _validate_resources(session, identity, plan)
        previous = await self._revision(session, task)
        revision = 1 if previous is None else previous.revision + 1
        definition = json.loads(_revision_definition(plan, rows))
        if require_runnable or plan.pay_with_own_account:
            definition["payer_user_id"] = await validate_plan_payer(session, plan, identity[1])
        encrypted = encrypt_pii(_encode(definition))
        async with session.begin_nested():
            session.add(
                TaskPlanRevision(
                    tenant_id=task.tenant_id,
                    task_id=task.id,
                    revision=revision,
                    scheduled_principal_id=identity[1] if plan.trigger.type == "schedule" else None,
                    definition_encrypted=encrypted,
                )
            )
            await session.flush()
            session.add_all(
                TaskPlanBinding(
                    tenant_id=task.tenant_id,
                    task_id=task.id,
                    revision=revision,
                    name=binding.name,
                    **_binding_values(binding),
                )
                for binding in plan.bindings
            )
            task.version += 1
            await session.flush()
        return PlanReference(task.id, revision, task.version)

    @with_db_session
    async def get_reference(self, task_id: int, *, revision: int | None = None, session=None) -> PlanReference | None:
        """Read current or historical revision identity using task visibility."""
        identity = await task_service._actor(session, ActionType.VIEW)
        task = await task_service._task(session, task_id, identity)
        if revision is not None and (type(revision) is not int or revision <= 0):
            raise ExecutionPlanError("invalid_plan_revision")
        stored = await self._revision(session, task, revision)
        return PlanReference(task.id, stored.revision, task.version) if stored else None

    @with_db_session
    async def get_plan(self, task_id: int, *, revision: int | None = None, session=None) -> dict:
        """Read current or historical published plan without exposing encrypted blobs or secrets."""
        identity = await task_service._actor(session, ActionType.VIEW)
        task = await task_service._task(session, task_id, identity)
        if revision is not None and (type(revision) is not int or revision <= 0):
            raise ExecutionPlanError("invalid_plan_revision")
        stored = await self._revision(session, task, revision)
        if stored is None:
            return {
                "task_id": task.id,
                "revision": None,
                "published_at": None,
                "plan": None,
                "scenarios": [],
            }
        definition = json.loads(decrypt_pii(stored.definition_encrypted))
        plan = parse_execution_plan(_encode(definition["plan"]))
        plan_data = plan.model_dump(mode="json", exclude_none=False)
        for binding in plan_data.get("bindings") or []:
            if isinstance(binding, dict) and isinstance(binding.get("credential_pin"), dict):
                pin = binding["credential_pin"]
                binding["credential_pin"] = {
                    k: v for k, v in pin.items() if k in {"kind", "connection_id", "grant_id", "account_id"}
                }
        scenarios: list[dict[str, object]] = []
        if _permits(identity, "agentscenario", ActionType.VIEW):
            raw_scenarios = (definition.get("methodology") or {}).get("scenarios") or {}
            for sid, snap in raw_scenarios.items():
                if isinstance(snap, dict):
                    scenarios.append(
                        {
                            "id": int(sid) if str(sid).isdigit() else sid,
                            "name": str(snap.get("name") or ""),
                        }
                    )
        published_at = getattr(stored, "created_at", None)
        return {
            "task_id": task.id,
            "revision": int(stored.revision),
            "published_at": published_at.isoformat() if published_at is not None else None,
            "plan": plan_data,
            "scenarios": scenarios,
        }

    @with_db_session
    async def load_for_admission(self, task_id: int, expected_revision: int, session=None) -> AdmissionPlan:
        """Use the authenticated actor within T04's authorized admission transaction."""
        identity = await task_service._actor(session, ActionType.VIEW)
        return await self._load_admission(session, identity, task_id, expected_revision, scheduled=False)

    async def load_for_scheduled_admission(
        self, task_id: int, expected_revision: int, *, principal_id: int, session
    ) -> AdmissionPlan:
        """Use the principal from a locked, authorized scheduler trigger.

        Only the internal scheduler calls this entry point. Its concrete tenant
        and persisted trigger principal come from T04. The current revision
        must have been validated and published under that same principal.
        """
        tenant_id = current_tenant_id()
        if (
            get_current_user() is not None
            or is_bypass()
            or type(tenant_id) is not int
            or tenant_id <= 0
            or type(principal_id) is not int
            or principal_id <= 0
        ):
            raise PermissionError("scheduled_principal_unavailable")
        user = await session.scalar(
            select(User)
            .where(User.id == principal_id, User.is_active.is_(True))
            .execution_options(populate_existing=True)
        )
        if user is None:
            raise PermissionError("scheduled_principal_unavailable")
        try:
            with permission_scope(user):
                identity = await task_service._actor(session, ActionType.VIEW, member_channel="web")
        except PermissionError:
            raise PermissionError("scheduled_principal_unavailable") from None
        with permission_scope(user, member_grants=workspace_grants(identity[2])):
            return await self._load_admission(session, identity, task_id, expected_revision, scheduled=True)

    async def _load_admission(self, session, identity, task_id, expected_revision, *, scheduled):
        if not _permits(identity, "plannertask", ActionType.VIEW):
            raise PermissionError("task_view_denied")
        task = await task_service._task(session, task_id, identity)
        stored = await self._revision(session, task)
        if (
            stored is None
            or type(expected_revision) is not int
            or stored.revision != expected_revision
            or task.status in {"done", "cancelled"}
        ):
            raise ExecutionPlanError("plan_revision_unavailable")
        if scheduled:
            if stored.scheduled_principal_id is None:
                raise ExecutionPlanError("schedule_unavailable")
            if stored.scheduled_principal_id != identity[1]:
                raise PermissionError("scheduled_principal_unavailable")
        definition = json.loads(decrypt_pii(stored.definition_encrypted))
        plan = parse_execution_plan(_encode(definition["plan"]))
        payer = None
        if "payer_user_id" in definition:
            payer = await validate_plan_payer(session, plan, identity[1])
            if definition["payer_user_id"] != payer:
                raise ExecutionPlanError("payer_consent_required")
        if scheduled and plan.trigger.type != "schedule":
            raise ExecutionPlanError("schedule_unavailable")
        rows = await session.scalars(
            select(TaskPlanBinding)
            .where(
                TaskPlanBinding.tenant_id == task.tenant_id,
                TaskPlanBinding.task_id == task.id,
                TaskPlanBinding.revision == stored.revision,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        actual = {
            row.name: {"kind": row.kind, "source_id": row.source_id, "connection_id": row.connection_id} for row in rows
        }
        if actual != {binding.name: _binding_values(binding) for binding in plan.bindings}:
            raise ExecutionPlanError("resource_unavailable")
        await _active_scenarios(session, identity, plan)
        resources = await _validate_resources(session, identity, plan)
        return AdmissionPlan(
            PlanReference(task.id, stored.revision, task.version),
            plan,
            _encode(definition["methodology"]),
            resources,
            payer,
        )


execution_plan_service = ExecutionPlanService()
