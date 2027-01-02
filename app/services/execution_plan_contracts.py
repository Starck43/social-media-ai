"""Versioned data contract for canonical task execution plans."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from app.integrations.catalog import task_capabilities
from app.integrations.catalog.task_capabilities import Direction, PinKind, ResourceKind
from app.integrations.task_resource_pins import parse_credential_pin, read_credential_pin
from app.integrations.task_resources import ResolutionIssue, ResourceSelection
from app.services.task_parameters import ParameterError, ReadWindow, _unexpected_paths, parse_step_parameters
from app.services.task_plans import _parse_trigger, parse_task_plan, task_plan_block
from app.tasks.cron import validate_cron
from app.types import AgentActionType, BotTriggerType

MAX_BINDINGS = 500
MAX_STEPS = 12
MAX_EFFECT_PREVIEW_ITEMS = 50
Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
PositiveID = Annotated[int, Field(gt=0, le=2147483647)]
Port = Literal["posts", "analysis", "mail", "groups", "messages", "threads", "files", "pages", "work_items"]


class ExecutionPlanError(ValueError):
    """Fixed error code for consumers and preview surfaces."""

    def __init__(self, code: str, *, auth_provider: str | None = None):
        super().__init__(code)
        self.auth_provider = auth_provider


def binding_failure(
    issue: ResolutionIssue, capability_id: str, selection: ResourceSelection, *, error_type=ExecutionPlanError
):
    """Preserve the connector that refused this exact selection at admission or execution."""
    capability = task_capabilities.CAPABILITIES.get(capability_id)
    if issue != ResolutionIssue.REAUTH or capability is None:
        return error_type(issue.value)
    if capability.provider == "vk" and (selection.vk_access is None or selection.vk_access.mode != "user"):
        return error_type(issue.value)
    code = "reauthorization_required" if capability.kind == ResourceKind.DISK_FOLDER else issue.value
    return error_type(code, auth_provider=capability.provider)


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class Binding(Contract):
    name: Name
    capability: str = Field(max_length=80)
    resource_id: PositiveID
    path: str | None = Field(default=None, max_length=1024)
    credential_pin: dict[str, JsonValue] | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_pin(cls, data):
        if not isinstance(data, Mapping):
            return data
        pin = read_credential_pin(data)
        fields = {"vk_access", "telegram_grant", "workspace_account", "credential_pin"}
        return {
            **{key: value for key, value in data.items() if key not in fields},
            "credential_pin": asdict(pin) if pin is not None else None,
        }

    def selection(self) -> ResourceSelection:
        capability = task_capabilities.CAPABILITIES.get(self.capability)
        if capability is None or capability.kind not in {
            ResourceKind.SOCIAL_SOURCE,
            ResourceKind.MAIL_FOLDER,
            ResourceKind.DISK_FOLDER,
            ResourceKind.CRM,
        }:
            raise ExecutionPlanError("unsupported_capability")
        return ResourceSelection(
            kind=capability.kind,
            resource_id=self.resource_id,
            path=self.path,
            credential_pin=parse_credential_pin(self.credential_pin),
        )


class Trigger(Contract):
    type: Literal["once", "schedule"] = "once"
    cron: str | None = Field(default=None, max_length=100)
    timezone: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def check_schedule(self):
        parsed = _parse_trigger(self.model_dump())
        if parsed.cron != self.cron or parsed.timezone != self.timezone:
            raise ValueError("invalid_schedule")
        if self.type == "schedule" and (not self.timezone or not validate_cron(self.cron)):
            raise ValueError("invalid_schedule")
        if self.type == "once" and (self.cron is not None or self.timezone is not None):
            raise ValueError("invalid_schedule")
        return self


class LegacyEffects(Contract):
    trigger_type: Literal[*tuple(item.name for item in BotTriggerType)] | None = None
    trigger_config: dict[str, JsonValue] = Field(default_factory=dict)
    action_type: Literal[*tuple(item.name for item in AgentActionType)] | None = None
    rate_limit_per_hour: int | None = Field(default=None, ge=0, le=2147483647)
    cooldown_seconds: int | None = Field(default=None, ge=0, le=2147483647)


class NativeEffectPreview(Contract):
    """Dry-run configuration for one bounded cached-source keyword preview."""

    keywords: tuple[Annotated[str, Field(min_length=1, max_length=80)], ...] = Field(min_length=1, max_length=8)
    mode: Literal["any", "all"] = "any"
    case_sensitive: bool = False
    rate_limit_per_hour: int | None = Field(default=None, ge=0, le=2147483647)
    cooldown_seconds: int | None = Field(default=None, ge=0, le=2147483647)

    @model_validator(mode="after")
    def check_terms(self):
        terms = self.keywords
        if any(term != term.strip() or not term.isprintable() for term in terms):
            raise ValueError("invalid_effect_preview_keywords")
        normal = terms if self.case_sensitive else tuple(term.lower() for term in terms)
        if len(set(normal)) != len(terms):
            raise ValueError("invalid_effect_preview_keywords")
        return self


class MentionFilter(Contract):
    kind: Literal["USER_MENTION"]
    # The legacy matcher constructs a regular expression. Only literal handles
    # may enter it, including when a persisted revision is parsed again.
    usernames: tuple[Annotated[str, Field(pattern=r"^@?[A-Za-z0-9_]{1,64}$")], ...] = Field(min_length=1, max_length=8)


class ActivityFilter(Contract):
    kind: Literal["ACTIVITY_SPIKE"]
    baseline_period_hours: int = Field(ge=1, le=720)
    spike_multiplier: float = Field(gt=0, le=1000, allow_inf_nan=False)


class SentimentFilter(Contract):
    kind: Literal["SENTIMENT_THRESHOLD"]
    direction: Literal["below", "above"]
    threshold: float = Field(ge=0, le=1, allow_inf_nan=False)


class FilteredRehearsal(Contract):
    condition: MentionFilter | ActivityFilter | SentimentFilter = Field(discriminator="kind")
    rate_limit_per_hour: int = Field(default=1, ge=0, le=1)
    cooldown_seconds: int = Field(default=0, ge=0, le=86400)


class NativeEffectRehearsal(NativeEffectPreview):
    """One non-billable cached action witness; no production capability is selected."""

    rate_limit_per_hour: int = Field(default=1, ge=0, le=1)
    cooldown_seconds: int = Field(default=0, ge=0, le=86400)


@dataclass(frozen=True)
class Operation:
    output: Port | None
    input_port: Port | None = None
    resource_kind: ResourceKind | None = None
    llm: bool = False
    partial: bool = False


OPERATIONS = MappingProxyType(
    {
        "web.search": Operation("pages", partial=True),
        "web.fetch": Operation("pages", "pages", partial=True),
        "web.analyze": Operation("analysis", "pages", llm=True),
        "social.collect": Operation("posts", resource_kind=ResourceKind.SOCIAL_SOURCE, partial=True),
        "social.cached": Operation("posts", resource_kind=ResourceKind.SOCIAL_SOURCE, partial=True),
        "social.analyze": Operation("analysis", "posts", llm=True),
        "social.digest": Operation(None, "analysis", llm=True, partial=True),
        "mail.read_headers": Operation("mail", resource_kind=ResourceKind.MAIL_FOLDER, partial=True),
        "mail.group_by_sender": Operation("groups", "mail", partial=True),
        "messages.store_groups": Operation("threads", "groups"),
        "contacts.adopt_profiles": Operation(None, "messages"),
        "messages.read_connected": Operation("messages", partial=True),
        "messages.group_by_sender": Operation("threads", "messages"),
        "messages.triage": Operation(None, "threads", llm=True, partial=True),
        "disk.list_folder": Operation("files", resource_kind=ResourceKind.DISK_FOLDER, partial=True),
        "crm.read": Operation("crm_items", resource_kind=ResourceKind.CRM, partial=True),
        "planner.read_calendar": Operation("work_items", partial=True),
    }
)


class Step(Contract):
    name: Name
    operation: str = Field(max_length=64)
    inputs: dict[Port, tuple[Name, ...]] = Field(default_factory=dict)
    bindings: tuple[Name, ...] = Field(default=(), max_length=MAX_BINDINGS)
    scenario_id: PositiveID | None = None
    on_failure: Literal["stop", "continue_partial"] = "stop"
    # Typed operation parameters, validated by `task_parameters`. The flat
    # `max_items`/`window` below remain readable for revisions written before
    # parameters existed; a step may use one form, never both.
    parameters: dict[str, JsonValue] | None = None
    max_items: int | None = Field(default=None, gt=0, le=1000)
    window: ReadWindow | None = None
    account_scope: Literal["all_connected", "selected"] = "all_connected"
    connection_ids: tuple[PositiveID, ...] = ()

    @field_validator("parameters")
    @classmethod
    def check_parameter_size(cls, parameters: dict[str, JsonValue] | None):
        if parameters is not None and len(parameters) > 32:
            raise ValueError("invalid_step_parameters")
        return parameters


class ExecutionPlan(Contract):
    version: Literal[1] = Field(default=1)
    steps: tuple[Step, ...] = Field(min_length=1, max_length=MAX_STEPS)
    bindings: tuple[Binding, ...] = Field(default=(), max_length=MAX_BINDINGS)
    trigger: Trigger = Field(default_factory=Trigger)
    dry_run: bool = False
    pay_with_own_account: bool = False
    # Only the legacy adapter constructs this block. It is also used to
    # reconstruct the exact compatibility projection for a later backfill.
    social_plan: dict[str, JsonValue] | None = None
    legacy_effects: LegacyEffects | None = None
    effect_preview: NativeEffectPreview | None = Field(default=None, exclude_if=lambda value: value is None)
    effect_rehearsal: NativeEffectRehearsal | FilteredRehearsal | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("version", mode="before")
    @classmethod
    def check_version(cls, version):
        if type(version) is not int or version != 1:
            raise ValueError("unsupported_plan_version")
        return version

    @model_validator(mode="after")
    def check_graph(self):
        bindings = {binding.name: binding for binding in self.bindings}
        # A Drive folder is an input to a standalone document run, never implicit processing consent.
        if any(b.capability == "google_drive.folders.list" for b in self.bindings) and (
            len(self.steps) != 1 or self.steps[0].operation != "disk.list_folder" or self.social_plan is not None
        ):
            raise ExecutionPlanError("unsupported_execution_operation")
        if len(bindings) != len(self.bindings):
            raise ExecutionPlanError("duplicate_binding")
        if self.effect_preview is not None and (not self.dry_run or self.effect_rehearsal is not None):
            raise ExecutionPlanError("invalid_effect_preview")
        if self.effect_preview is not None or self.effect_rehearsal is not None:
            step = self.steps[0]
            if (
                self.pay_with_own_account
                or self.trigger.type != "once"
                or self.social_plan is not None
                or self.legacy_effects is not None
                or len(self.steps) != 1
                or len(bindings) != 1
                or step.operation != "social.cached"
                or self.bindings[0].capability != "vk.posts.read"
                or (pin := self.bindings[0].selection().vk_access) is None
                or pin.mode != "api"
                or step.bindings != tuple(bindings)
                or step.parameters is not None
                or step.on_failure != "stop"
                or step.max_items is None
                or step.max_items > MAX_EFFECT_PREVIEW_ITEMS
            ):
                raise ExecutionPlanError("invalid_effect_preview")
        social = parse_task_plan(self.social_plan) if self.social_plan is not None else None
        if social is not None:
            social_bindings = tuple(
                binding
                for binding in self.bindings
                if task_capabilities.CAPABILITIES.get(binding.capability) is not None
                and task_capabilities.CAPABILITIES[binding.capability].kind == ResourceKind.SOCIAL_SOURCE
            )
            social_steps = tuple(step for step in self.steps if step.operation.startswith("social."))
            stages = (
                social.pipeline.stages
                if social.pipeline
                else (
                    ("collect", "analyze")
                    if len(social_steps) == 2 and social_steps[0].operation == "social.collect"
                    else ("analyze",) if len(social_steps) == 2 else ("collect",)
                )
            )
            for binding in social_bindings:
                selection = binding.selection()
                if (
                    selection.kind != ResourceKind.SOCIAL_SOURCE
                    or task_capabilities.CAPABILITIES[binding.capability].provider not in social.platforms
                    or (
                        task_capabilities.CAPABILITIES[binding.capability].pin_kind == PinKind.VK_CREDENTIAL
                        and selection.vk_access != social.vk_access
                    )
                ):
                    raise ExecutionPlanError("legacy_selection_mismatch")
            if sorted(binding.resource_id for binding in social_bindings) != sorted(social.source_ids):
                raise ExecutionPlanError("legacy_selection_mismatch")
            if social_steps != _social_steps(stages, social_bindings, social.scenario_id):
                raise ExecutionPlanError("invalid_social_route")
            if (
                self.trigger.type != social.trigger.type
                or self.trigger.cron != social.trigger.cron
                or (social.trigger.timezone is not None and self.trigger.timezone != social.trigger.timezone)
            ):
                raise ExecutionPlanError("invalid_social_trigger")
        from app.services.web_research_bounds import MAX_FETCHES_PER_RUN, MAX_SEARCHES_PER_RUN

        producers = {}
        producer_steps = {}
        web_fetch_bound = 0
        if sum(step.operation == "web.search" for step in self.steps) > MAX_SEARCHES_PER_RUN:
            raise ExecutionPlanError("invalid_web_budget")
        used = set()
        for step in self.steps:
            operation = OPERATIONS.get(step.operation)
            if operation is None or step.name in producers:
                raise ExecutionPlanError("invalid_operation")
            if step.operation not in {"crm.read", "web.analyze"} and bool(operation.llm) != (
                step.scenario_id is not None
            ):
                raise ExecutionPlanError("invalid_scenario_binding")
            if step.on_failure == "continue_partial" and not operation.partial:
                raise ExecutionPlanError("invalid_failure_policy")
            expected = {operation.input_port} if operation.input_port else set()
            if step.operation == "web.fetch" and not step.inputs:
                expected = set()
            if step.inputs.keys() != expected:
                raise ExecutionPlanError("invalid_step_ports")
            for port, upstream in step.inputs.items():
                if not upstream or len(upstream) > MAX_STEPS or len(set(upstream)) != len(upstream):
                    raise ExecutionPlanError("invalid_step_ports")
                if any(producers.get(name) != port for name in upstream):
                    raise ExecutionPlanError("invalid_step_ports")
            if step.operation.startswith("web."):
                try:
                    parameters = parse_step_parameters(step.operation, step.parameters)
                except ParameterError as error:
                    raise ExecutionPlanError(error.code) from None
                if step.operation == "web.analyze" and (parameters.method is None) != (step.scenario_id is not None):
                    raise ExecutionPlanError("invalid_scenario_binding")
                if step.operation == "web.analyze" and parameters.method:
                    # An unmarked legacy search is a fixture, not user approval for a stock web brief.
                    for fetch_name in step.inputs["pages"]:
                        fetch = producer_steps[fetch_name]
                        if fetch.operation != "web.fetch" or any(
                            (producer_steps[name].parameters or {}).get("source") not in {"global_web", "exa"}
                            for name in fetch.inputs.get("pages", ())
                        ):
                            raise ExecutionPlanError("invalid_step_ports")
                if step.operation == "web.fetch":
                    if not step.inputs and not parameters.urls:
                        raise ExecutionPlanError("invalid_step_ports")
                    upstream_steps = [producer_steps[name] for name in step.inputs.get("pages", ())]
                    if any(up.operation != "web.search" for up in upstream_steps):
                        raise ExecutionPlanError("invalid_step_ports")
                    web_fetch_bound += len(parameters.urls) + sum(
                        parse_step_parameters(up.operation, up.parameters).fetch_top_n for up in upstream_steps
                    )
                    if web_fetch_bound > MAX_FETCHES_PER_RUN:
                        raise ExecutionPlanError("invalid_web_budget")
                if step.operation == "web.analyze" and any(
                    producer_steps[name].operation != "web.fetch" for name in step.inputs["pages"]
                ):
                    raise ExecutionPlanError("invalid_step_ports")
            if step.operation == "contacts.adopt_profiles":
                if not isinstance(step.parameters, Mapping) or any(
                    producer_steps[name].operation != "messages.read_connected"
                    or producer_steps[name].account_scope != "selected"
                    for name in step.inputs["messages"]
                ):
                    raise ExecutionPlanError("invalid_step_parameters")
            if step.operation == "messages.read_connected":
                if (step.account_scope == "selected") != bool(step.connection_ids):
                    raise ExecutionPlanError("invalid_account_scope")
                if len(set(step.connection_ids)) != len(step.connection_ids):
                    raise ExecutionPlanError("invalid_account_scope")
            elif step.connection_ids or step.account_scope != "all_connected":
                raise ExecutionPlanError("invalid_account_scope")
            if step.operation == "mail.read_headers":
                has_limit = step.max_items is not None or bool((step.parameters or {}).get("max_items"))
                if not has_limit or len(step.bindings) != 1:
                    raise ExecutionPlanError("invalid_mail_read")
            elif step.operation == "disk.list_folder":
                if step.window is not None:
                    raise ExecutionPlanError("invalid_step_parameters")
                has_limit = step.max_items is not None or (
                    isinstance(step.parameters, Mapping) and "max_items" in step.parameters
                )
                if not has_limit:
                    raise ExecutionPlanError("invalid_step_parameters")
            elif step.operation == "crm.read":
                if step.max_items is not None or step.window is not None or not isinstance(step.parameters, Mapping):
                    raise ExecutionPlanError("invalid_step_parameters")
            elif step.operation not in {"social.collect", "social.cached", "messages.read_connected"} and (
                step.max_items is not None or step.window is not None
            ):
                raise ExecutionPlanError("invalid_step_parameters")
            if step.parameters is not None:
                if step.max_items is not None or step.window is not None:
                    raise ExecutionPlanError("ambiguous_step_parameters")
                try:
                    parse_step_parameters(step.operation, step.parameters)
                except ParameterError as error:
                    raise ExecutionPlanError(error.code) from None
            allows_dynamic = (
                operation.resource_kind == ResourceKind.SOCIAL_SOURCE
                and social is not None
                and social.source_scope != "selected"
            )
            if (step.bindings and (operation.resource_kind is None or allows_dynamic)) or (
                not step.bindings and operation.resource_kind is not None and not allows_dynamic
            ):
                raise ExecutionPlanError("invalid_step_bindings")
            if len(set(step.bindings)) != len(step.bindings):
                raise ExecutionPlanError("invalid_step_bindings")
            for name in step.bindings:
                binding = bindings.get(name)
                if binding is None:
                    raise ExecutionPlanError("invalid_step_bindings")
                selection = binding.selection()
                capability = task_capabilities.CAPABILITIES[binding.capability]
                if selection.kind != operation.resource_kind or capability.direction != Direction.READ:
                    raise ExecutionPlanError("invalid_resource_direction")
                if not capability.supports(step.operation, selection.kind, Direction.READ):
                    raise ExecutionPlanError("unsupported_capability")
                used.add(name)
            producers[step.name] = operation.output
            producer_steps[step.name] = step
        if used != bindings.keys():
            raise ExecutionPlanError("unused_binding")
        if social is None and self.legacy_effects is not None:
            raise ExecutionPlanError("invalid_legacy_effects")
        return self


def _check_plan_size(raw_json: str) -> None:
    if not isinstance(raw_json, str) or len(raw_json.encode("utf-8")) > 256 * 1024:
        raise ExecutionPlanError("invalid_execution_plan")


def parse_execution_plan(raw_json: str) -> ExecutionPlan:
    """Canonical JSON parser for transports and for immutable revision lookup."""
    _check_plan_size(raw_json)
    try:
        return ExecutionPlan.model_validate_json(raw_json)
    except ValueError:
        raise ExecutionPlanError("invalid_execution_plan") from None


def parse_preview_plan(raw_json: str) -> tuple[ExecutionPlan, bool]:
    """Only preview may expand a selected VK read into an explicit graph."""
    _check_plan_size(raw_json)
    try:
        draft = json.loads(raw_json)
        if not isinstance(draft, dict) or draft.keys() != {"social_plan"}:
            return parse_execution_plan(raw_json), False
        raw = draft["social_plan"]
        social = parse_task_plan(raw)
        if (
            social.platforms != ("vk",)
            or social.source_scope != "selected"
            or social.vk_access is None
            or social.pipeline is not None
            or not isinstance(raw.get("window"), dict)
            or not isinstance(raw.get("trigger"), dict)
            or (social.trigger.type == "schedule" and not social.trigger.timezone)
            or len(social.source_ids) != len(raw["source_ids"])
            or _unexpected_paths(raw, task_plan_block(social))
        ):
            raise ExecutionPlanError("invalid_social_draft")
        bindings = tuple(
            Binding(
                name=f"src_{index}",
                capability="vk.posts.read",
                resource_id=source_id,
                vk_access=social.vk_access.to_dict(),
            )
            for index, source_id in enumerate(social.source_ids, 1)
        )
        analyze = social.scenario_id is not None
        plan = map_social_plan(
            {"task_plan": raw, "collect_before_analyze": analyze},
            job_type="analyze" if analyze else "collect",
            bindings=bindings,
        )
        return parse_execution_plan(plan.model_dump_json()), True
    except (ValueError, TypeError, RecursionError):
        raise ExecutionPlanError("invalid_execution_plan") from None


def map_social_plan(
    payload: dict,
    *,
    job_type: Literal["collect", "analyze"],
    bindings: tuple[Binding, ...] = (),
    dry_run: bool = False,
    effects: LegacyEffects | None = None,
    timezone: str = "UTC",
) -> ExecutionPlan | None:
    """Bridge a saved versioned plan. Legacy no-plan rows keep their own semantics."""
    if "task_plan" not in payload:
        return None
    if job_type not in {"collect", "analyze"}:
        raise ExecutionPlanError("unsupported_legacy_job")
    plan = parse_task_plan(payload["task_plan"])
    if plan.pipeline and job_type != "analyze":
        raise ExecutionPlanError("unsupported_legacy_job")
    if sorted(binding.resource_id for binding in bindings) != sorted(plan.source_ids):
        raise ExecutionPlanError("legacy_selection_mismatch")
    stages = (
        plan.pipeline.stages
        if plan.pipeline
        else (
            ("collect", "analyze")
            if job_type == "analyze" and payload.get("collect_before_analyze") is True
            else (job_type,)
        )
    )
    trigger = Trigger(
        type=plan.trigger.type,
        cron=plan.trigger.cron,
        timezone=(plan.trigger.timezone or timezone) if plan.trigger.type == "schedule" else None,
    )
    return ExecutionPlan(
        steps=_social_steps(stages, bindings, plan.scenario_id),
        bindings=bindings,
        trigger=trigger,
        dry_run=dry_run,
        social_plan=task_plan_block(plan),
        legacy_effects=effects,
    )


def _social_steps(stages, bindings, scenario_id) -> tuple[Step, ...]:
    reads = "social.collect" if "collect" in stages else "social.cached"
    steps = [Step(name="read_posts", operation=reads, bindings=tuple(binding.name for binding in bindings))]
    if "analyze" in stages:
        steps.append(
            Step(name="analyze", operation="social.analyze", inputs={"posts": ("read_posts",)}, scenario_id=scenario_id)
        )
    if "digest" in stages:
        steps.append(
            Step(name="digest", operation="social.digest", inputs={"analysis": ("analyze",)}, scenario_id=scenario_id)
        )
    return tuple(steps)
