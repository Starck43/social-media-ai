"""Typed, validated parameters for the operations a task plan may contain.

One place states *what an operation consumes*. A step either carries a
``parameters`` block that is validated against the operation's model here, or —
for the social read — the saved ``social_plan`` block is the parameter set and
this module validates it. Nothing here touches the database or an adapter, so
preview, publication, admission and the worker can share it.

The models deliberately do not repeat ``CollectionIntent``: their collection part
is normalised by the existing parser and then diffed against the stored block, so
a stored key that the parser would silently ignore is refused instead of lost.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from types import MappingProxyType
from typing import Annotated, Any, Literal, Mapping
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, field_validator, model_validator

from app.integrations.catalog.task_capabilities import ResourceKind
from app.services.ai.param_registry import ALL_PAYLOAD_PARAMS
from app.services.collection.intent import (
    CollectionIntent,
    CollectionIntentError,
    collection_block,
    parse_collection_intent,
)
from app.services.web_research_bounds import (
    DEFAULT_MAX_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    MAX_ALLOWED_BYTES,
    MAX_FETCHES_PER_RUN,
    MAX_SEARCH_RESULTS,
    MAX_TIMEOUT_SECONDS,
)

MAX_PARAMETER_ITEMS = 50
MAX_PARAMETER_TEXT = 200

PositiveInt = Annotated[int, Field(gt=0, le=2147483647)]
ShortText = Annotated[str, Field(max_length=MAX_PARAMETER_TEXT)]
Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class ParameterError(ValueError):
    """A fixed code a preview or a route can show without inventing prose."""

    def __init__(self, code: str, field: str | None = None) -> None:
        self.code = code
        self.field = field
        super().__init__(code)


class ParameterBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class ReadWindow(ParameterBlock):
    """Where a read starts and ends; the same shape the plan contract stores."""

    type: Literal["fixed", "since", "rolling"]
    start: date | None = None
    end: date | None = None
    days: Annotated[int, Field(gt=0, le=365)] | None = None

    @field_validator("start", "end", mode="before")
    @classmethod
    def parse_iso_date(cls, value):
        """JSON carries a date as text; a number or a bad string is still refused."""
        if value is None or isinstance(value, date):
            return value
        if not isinstance(value, str):
            raise ValueError("invalid_read_window")
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise ValueError("invalid_read_window") from None

    @model_validator(mode="after")
    def check_window(self):
        if self.type == "rolling":
            if self.days is None or self.start is not None or self.end is not None:
                raise ValueError("invalid_read_window")
        elif self.type == "since":
            if self.days is not None or self.start is None or self.end is not None:
                raise ValueError("invalid_read_window")
        elif (
            self.days is not None
            or self.start is None
            or self.end is None
            or not 0 <= (self.end - self.start).days < 365
        ):
            raise ValueError("invalid_read_window")
        return self


def _unexpected_paths(raw: Any, canonical: Any, prefix: str = "") -> list[str]:
    """Keys a caller sent that the canonical block does not contain."""
    if isinstance(raw, Mapping):
        if not isinstance(canonical, Mapping):
            return [prefix or "<root>"]
        unknown: list[str] = []
        for key, value in raw.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in canonical:
                unknown.append(path)
            else:
                unknown.extend(_unexpected_paths(value, canonical[key], path))
        return unknown
    if isinstance(raw, (list, tuple)):
        # A list is canonical when it parses; its members are not addressed by key.
        return []
    return []


def parse_collection_parameters(raw: Any) -> dict[str, Any]:
    """Return the canonical ``collection`` block, refusing keys that would be lost."""
    if not isinstance(raw, Mapping):
        raise ParameterError("invalid_collection_parameters")
    try:
        intent = parse_collection_intent({"collection": raw})
    except CollectionIntentError:
        raise ParameterError("invalid_collection_parameters") from None
    block = collection_block(intent)
    if _unexpected_paths(raw, block):
        raise ParameterError("unknown_collection_parameters")
    return block


class CollectionParameters(ParameterBlock):
    """Intent of a social read: which content, how many, in which window.

    Declares the canonical block's shape only; the rules stay in
    ``CollectionIntent``. ``check_canonical`` re-parses the dump through that
    parser, so a key the parser adds, drops or normalises differently fails here
    instead of silently diverging from what the runtime reads.
    """

    version: Annotated[int, Field(gt=0, le=1)] = 1
    content_types: list[Literal["posts", "comments"]] = Field(default_factory=lambda: ["posts"])
    engagement_types: list[Literal["likes", "reposts"]] = Field(default_factory=list)
    limit: Annotated[int, Field(gt=0, le=1000)] = 1000
    queries: Annotated[list[ShortText], Field(max_length=MAX_PARAMETER_ITEMS)] = Field(default_factory=list)
    queries_match: Literal["any", "all"] = "any"
    city: dict[str, ShortText] | None = None
    discovery: dict[str, JsonValue] = Field(default_factory=dict)
    comments: dict[str, JsonValue] = Field(default_factory=dict)
    candidates: dict[str, JsonValue] = Field(default_factory=dict)
    date_window: dict[str, ShortText | None] | None = None

    @model_validator(mode="after")
    def check_canonical(self):
        # Optional keys are absent, never `null`, in the canonical block.
        block = self.model_dump(exclude_none=True)
        if parse_collection_parameters(block) != block:
            raise ValueError("invalid_collection_parameters")
        return self


class SocialReadParameters(ParameterBlock):
    """Parameters a social read consumes.

    Validation entry point for the saved ``social_plan``: the read step itself
    carries no ``parameters`` block, because the social plan is already the typed
    parameter set and storing it twice would recreate the duplication this card
    removes.
    """

    collection: CollectionParameters
    # Absent in older plans which used an independent discovery phrase list.
    search_platforms: list[Literal["vk", "telegram"]] | None = None
    window: ReadWindow | None = None

    goal: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def check_search(self):
        platforms = self.search_platforms
        if platforms is None and "search_platforms" in self.model_fields_set:
            raise ValueError("invalid_search_scope")
        if platforms is not None:
            discovery = self.collection.discovery
            if (
                len(platforms) != len(set(platforms))
                or (platforms and not self.collection.queries)
                or discovery.get("queries")
                or ("vk" not in platforms and discovery.get("city"))
                or (platforms and not (discovery.get("people") and discovery.get("communities")))
            ):
                raise ValueError("invalid_search_scope")
        return self


class MailReadParameters(ParameterBlock):
    """Parameters ``mail.read_headers`` consumes: a bounded window and a page cap."""

    window: ReadWindow | None = None
    max_items: Annotated[int, Field(ge=1, le=1000)]


class DiskReadParameters(ParameterBlock):
    """Parameters ``disk.list_folder`` consumes: a bounded cap, never a folder path."""

    max_items: Annotated[int, Field(ge=1, le=1000)]
    recursive: bool = False

    @field_validator("recursive")
    @classmethod
    def refuse_recursive(cls, value: bool) -> bool:
        if value:
            raise ValueError("invalid_step_parameters")
        return value


class ConnectedMessageParameters(ParameterBlock):
    """Optional bounds for a connected correspondence read."""

    window: ReadWindow | None = None
    max_items: Annotated[int, Field(ge=1, le=1000)] | None = None


class ContactAdoptParameters(ParameterBlock):
    """Only opaque explicit profile-grant references; never raw message IDs."""

    grant_refs: tuple[str, ...] = Field(min_length=1, max_length=100)

    @field_validator("grant_refs", mode="before")
    @classmethod
    def _grant_refs(cls, value):
        from app.services.task_contact_evidence import validate_contact_grant_refs

        return validate_contact_grant_refs(value)


class MailGroupParameters(ParameterBlock):
    """Grouping by sender takes no parameters; the block is accepted empty."""


class StoreGroupsParameters(ParameterBlock):
    """Persisting sender groups takes no parameters; the block is accepted empty."""


DEFAULT_TRIAGE_BATCH_SIZE = 15
MAX_TRIAGE_BATCH_SIZE = 20
MAX_TRIAGE_PAID_CALLS = 20


class TriageParameters(ParameterBlock):
    """Bounded parameters for a plan-level correspondence triage step (P22-T25 / P22-T69).

    Zero-spend default: ``allow_paid_model`` defaults to ``False`` and
    ``max_paid_calls`` defaults to ``0``. Paid batched scenario classification
    runs ONLY when ``allow_paid_model=True`` AND ``max_paid_calls > 0`` (with
    ``pay_with_own_account=True`` on live runs).
    """

    max_items: int | None = Field(default=None, gt=0, le=200)
    allow_paid_model: bool = Field(
        default=False,
        description="Explicit opt-in for batched scenario LLM classification (zero-spend default: False).",
    )
    batch_size: int = Field(
        default=DEFAULT_TRIAGE_BATCH_SIZE,
        ge=1,
        le=MAX_TRIAGE_BATCH_SIZE,
        description="Number of threads grouped into one batched LLM call (1..20, default 15).",
    )
    max_paid_calls: int = Field(
        default=0,
        ge=0,
        le=MAX_TRIAGE_PAID_CALLS,
        description="Hard cap on paid LLM calls per triage run (0 disables paid calls).",
    )
    max_paid_threads: int | None = Field(
        default=None,
        gt=0,
        le=200,
        description="Optional explicit cap on threads eligible for paid classification in one run.",
    )

    def paid_classification_enabled(self) -> bool:
        """Return True only when both explicit opt-in and a positive call cap are configured."""
        return bool(self.allow_paid_model) and int(self.max_paid_calls or 0) > 0


class AnalysisParameters(ParameterBlock):
    """Optional targets and the expected result for an LLM analysis step.

    Targets reuse the declared payload vocabulary (``PAYLOAD_PARAMS``), so a
    scenario that asks for brands can never receive hashtags under that name.
    ``scenario_id`` stays on the step; the revision pins its methodology.
    """

    targets: dict[str, Annotated[list[ShortText], Field(max_length=MAX_PARAMETER_ITEMS)]] = Field(default_factory=dict)
    result_hint: str | None = Field(default=None, max_length=1000)

    @field_validator("targets")
    @classmethod
    def check_targets(cls, targets: dict[str, list[str]]):
        unknown = set(targets) - set(ALL_PAYLOAD_PARAMS)
        if unknown:
            raise ValueError("unknown_analysis_target")
        return targets


class DigestParameters(ParameterBlock):
    period: Literal["day", "week", "month"] | None = None
    group_by: Name | None = None
    time_breakdown: bool = False
    window: ReadWindow | None = None


# Web research bounds mirror ``WebSearchRequest``/``WebFetchRequest`` and the
# existing ``WebResearchBudget`` caps, so a revision can never declare more work
# than the runtime budget admits.
MAX_WEB_RESULTS = MAX_SEARCH_RESULTS
MAX_WEB_URLS = 5
MAX_WEB_FETCHES_PER_RUN = MAX_FETCHES_PER_RUN
MAX_WEB_QUERY = 400
MIN_WEB_URL = 8
MAX_WEB_URL = 2000


def _clean_web_query(value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned or len(cleaned) > MAX_WEB_QUERY or any(ord(char) < 32 for char in cleaned):
        raise ValueError("invalid_query")
    return cleaned


def _clean_web_urls(urls: list[str]) -> list[str]:
    """Validate URL syntax without DNS; the service rechecks public access at each run."""
    result: list[str] = []
    for raw in urls or []:
        if not isinstance(raw, str):
            raise ValueError("invalid_url")
        trimmed = raw.strip()
        if not trimmed:
            continue
        if not MIN_WEB_URL <= len(trimmed) <= MAX_WEB_URL or any(ord(char) < 33 for char in trimmed):
            raise ValueError("invalid_url")
        parts = urlsplit(trimmed)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
            raise ValueError("invalid_url")
        _ = parts.port  # Access validates a malformed or out-of-range explicit port.
        if trimmed not in result:
            result.append(trimmed)
    if len(result) > MAX_WEB_URLS:
        raise ValueError("invalid_url")
    return result


class WebAnalysisParameters(AnalysisParameters):
    """Only opt-in, explicitly versioned built-ins may omit a scenario pin."""

    method: Literal["brief_v1"] | None = None


class WebSearchParameters(ParameterBlock):
    """Discovery bounds for ``web.search``: a query and how many hits it may return.

    ``fetch_top_n`` is a planning bound for the downstream ``web.fetch`` step, not
    a permission for this step to read a page: canonical search never fetches.
    """

    # Absent on previously approved, test-only discovery revisions.
    source: Literal["global_web", "exa"] | None = None
    query: str = Field(min_length=1, max_length=MAX_WEB_QUERY)
    max_results: Annotated[int, Field(ge=1, le=MAX_WEB_RESULTS)] = 3
    fetch_top_n: Annotated[int, Field(ge=0, le=MAX_WEB_RESULTS)] = 2

    @field_validator("query")
    @classmethod
    def check_query(cls, value: str) -> str:
        return _clean_web_query(value)

    @model_validator(mode="after")
    def check_fetch_bound(self):
        # More candidates than hits can never be satisfied; refuse it at authoring.
        if self.fetch_top_n > self.max_results or (self.source and not self.fetch_top_n):
            raise ValueError("invalid_step_parameters")
        return self


class WebFetchParameters(ParameterBlock):
    """Reading bounds for ``web.fetch``: explicit URLs plus byte/timeout caps.

    ``fetch_mode`` stays ``http_plain``: the canonical plan never activates the
    browser path (P20-T05).
    """

    urls: Annotated[list[str], Field(max_length=MAX_WEB_URLS)] = Field(default_factory=list)
    max_bytes: Annotated[int, Field(ge=1024, le=MAX_ALLOWED_BYTES)] = DEFAULT_MAX_BYTES
    timeout_seconds: Annotated[float, Field(ge=1.0, le=MAX_TIMEOUT_SECONDS, allow_inf_nan=False)] = (
        DEFAULT_TIMEOUT_SECONDS
    )
    save_evidence: bool = False
    data_boundary: Literal["local_only", "company", "cloud"] = "cloud"
    fetch_mode: Literal["http_plain"] = "http_plain"

    @field_validator("urls")
    @classmethod
    def check_urls(cls, urls: list[str]) -> list[str]:
        return _clean_web_urls(urls)


CRM_ENTITY_KINDS = ("contact", "deal", "external_task")
CRM_DEDUP_KEYS = ("email", "phone", "external_id")
CRM_DESTINATIONS = ("contact_core", "preview")
# Provider-independent variable vocabulary a scenario may bind; values live in ``CrmReadParameters`` only.
CRM_VARIABLES = tuple(
    f"crm.{name}"
    for name in (
        "connection",
        "entity_kind",
        "filter",
        "watermark",
        "field_mapping",
        "dedup_key",
        "destination",
        "dry_run",
    )
)
MAX_CRM_FILTER_KEYS = 10
MAX_CRM_MAPPED_FIELDS = 30


class CrmReadParameters(ParameterBlock):
    """Parameters ``crm.read`` consumes: connection, entity kind, bounded filter, mapping, dedup, destination.

    ``dry_run`` defaults to true: the first run of an import only previews what would be created.
    No credential, token or PII value belongs here; provider fields appear only as mapping names.
    """

    connection: PositiveInt
    entity_kind: Literal["contact", "deal", "external_task"]
    filter: dict[ShortText, ShortText | int | bool] = Field(default_factory=dict)
    watermark: Annotated[str, Field(max_length=40)] | None = None
    field_mapping: dict[Name, ShortText] = Field(default_factory=dict)
    dedup_key: Literal["email", "phone", "external_id"] = "external_id"
    destination: Literal["contact_core", "preview"] = "preview"
    dry_run: bool = True
    max_items: Annotated[int, Field(ge=1, le=1000)] = 200

    @field_validator("watermark")
    @classmethod
    def check_watermark(cls, value):
        if value is not None:
            try:
                datetime.fromisoformat(value)
            except ValueError:
                raise ValueError("invalid_step_parameters") from None
        return value

    @field_validator("filter")
    @classmethod
    def bound_filter(cls, value):
        if len(value) > MAX_CRM_FILTER_KEYS:
            raise ValueError("invalid_step_parameters")
        return value

    @field_validator("field_mapping")
    @classmethod
    def bound_mapping(cls, value):
        if len(value) > MAX_CRM_MAPPED_FIELDS:
            raise ValueError("invalid_step_parameters")
        return value

    @model_validator(mode="after")
    def contacts_only_to_core(self):
        if self.destination == "contact_core" and self.entity_kind != "contact":
            raise ValueError("invalid_step_parameters")
        return self


class PlannerReadCalendarParameters(ParameterBlock):
    """Typed read-only parameters for first-party planner and calendar discovery."""

    scope: Literal["mine", "team", "calendar"] = "mine"
    query: str | None = Field(default=None, max_length=120)
    status: Literal["open", "done", "all"] = "open"
    max_items: int = Field(default=25, ge=1, le=50)
    window: ReadWindow | None = None

    @field_validator("query")
    @classmethod
    def _clean_query(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


PARAMETER_MODELS = MappingProxyType(
    {
        "social.collect": SocialReadParameters,
        "social.cached": SocialReadParameters,
        "social.analyze": AnalysisParameters,
        "social.digest": DigestParameters,
        "mail.read_headers": MailReadParameters,
        "mail.group_by_sender": MailGroupParameters,
        "messages.store_groups": StoreGroupsParameters,
        "contacts.adopt_profiles": ContactAdoptParameters,
        "messages.read_connected": ConnectedMessageParameters,
        "messages.group_by_sender": MailGroupParameters,
        "messages.triage": TriageParameters,
        "disk.list_folder": DiskReadParameters,
        "web.search": WebSearchParameters,
        "web.fetch": WebFetchParameters,
        "web.analyze": WebAnalysisParameters,
        "crm.read": CrmReadParameters,
        "planner.read_calendar": PlannerReadCalendarParameters,
    }
)

# Which editor fields an operation makes necessary. Nothing is rendered for an
# operation that is not in the graph, so the form cannot ask for a value no step
# will read.
_FIELDS = MappingProxyType(
    {
        "social.collect": ("platform", "query", "match_mode", "window", "location"),
        "social.cached": ("platform", "query", "match_mode", "window", "location"),
        "social.analyze": ("scenario", "targets"),
        "social.digest": ("digest_period", "digest_group", "digest_window"),
        "mail.read_headers": ("mail_folders", "window", "max_items"),
        "mail.group_by_sender": (),
        "messages.store_groups": ("destination",),
        "messages.triage": ("scenario",),
        "disk.list_folder": ("folder_path", "max_items"),
        "web.search": ("web_mode", "web_query", "web_max_results", "web_fetch_top_n"),
        "web.fetch": (
            "web_mode",
            "web_urls",
            "web_max_bytes",
            "web_timeout_seconds",
            "web_save_evidence",
            "web_data_boundary",
        ),
        "web.analyze": ("web_scenario_id", "web_targets"),
        "crm.read": (
            "connection",
            "entity_kind",
            "filter",
            "watermark",
            "field_mapping",
            "dedup_key",
            "destination",
            "dry_run",
            "max_items",
        ),
        "planner.read_calendar": ("scope", "query", "status", "max_items", "window"),
    }
)

# Editor selectors the bound resource kind decides, independent of operations.
_KIND_FIELDS = MappingProxyType(
    {
        ResourceKind.SOCIAL_SOURCE: ("source",),
        ResourceKind.MAIL_FOLDER: (),
        ResourceKind.DISK_FOLDER: ("folder_path",),
        ResourceKind.PORTAL: ("portal_filter",),
        ResourceKind.PAIRED_ROOT: ("root_path",),
        ResourceKind.CRM: ("connection",),
    }
)


# Kept as a named export alongside `PARAMETER_MODELS` for callers validating CRM parameters directly.
CRM_PARAMETER_MODELS = MappingProxyType({"crm.read": CrmReadParameters})


def crm_parameters_from_scenario(
    scope_or_scenario: Any,
    *,
    connection_id: int,
    overrides: Mapping[str, Any] | None = None,
) -> CrmReadParameters:
    """Build validated ``CrmReadParameters`` from a scenario/template ``scope.crm`` plus chosen connection.

    Never reads a connection from the template; always injects the user-selected ``connection_id``
    and keeps ``dry_run=True`` unless explicitly overridden.
    """
    scope = scope_or_scenario if isinstance(scope_or_scenario, Mapping) else getattr(scope_or_scenario, "scope", None)
    crm_defaults = scope.get("crm") if isinstance(scope, Mapping) and isinstance(scope.get("crm"), Mapping) else {}
    merged: dict[str, Any] = {k: v for k, v in crm_defaults.items() if k != "connection"}
    if overrides:
        for key, value in overrides.items():
            if key == "connection":
                continue
            if value is not None:
                merged[key] = value
    merged["connection"] = connection_id
    return parse_crm_parameters(merged)


def parse_crm_parameters(raw: Any) -> CrmReadParameters:
    """Validate a `crm.read` parameter block; same fixed error codes as `parse_step_parameters`."""
    if not isinstance(raw, Mapping):
        raise ParameterError("invalid_step_parameters")
    try:
        return CrmReadParameters.model_validate(dict(raw))
    except ValidationError as error:
        locations = error.errors(include_url=False, include_context=False, include_input=False)
        top_level = {item["loc"][0] for item in locations if item["loc"]}
        field = next(iter(top_level)) if len(top_level) == 1 else None
        raise ParameterError("invalid_step_parameters", field if field in _FIELDS["crm.read"] else None) from None


def parse_step_parameters(operation: str, raw: Any) -> ParameterBlock:
    """Validate one step's parameters against its operation's declared model."""
    model = PARAMETER_MODELS.get(operation)
    if model is None:
        raise ParameterError("invalid_operation")
    if raw is not None and not isinstance(raw, Mapping):
        raise ParameterError("invalid_step_parameters")
    try:
        return model.model_validate(dict(raw or {}))
    except ValidationError as error:
        locations = error.errors(include_url=False, include_context=False, include_input=False)
        top_level = {item["loc"][0] for item in locations if item["loc"]}
        field = next(iter(top_level)) if len(top_level) == 1 else None
        allowed = _FIELDS.get(operation, ())
        raise ParameterError("invalid_step_parameters", field if field in allowed else None) from None


def social_read_parameters(raw_plan: Mapping[str, Any]) -> SocialReadParameters:
    """Validate the read intent of a saved social plan without storing it twice."""
    collection = raw_plan.get("collection")
    window = raw_plan.get("window")
    try:
        return SocialReadParameters.model_validate(
            {
                "collection": parse_collection_parameters(collection if collection is not None else {}),
                "window": window,
                "goal": raw_plan.get("goal"),
            }
        )
    except ValueError:
        raise ParameterError("invalid_step_parameters") from None


def editor_fields(operations: Any, kinds: Any = (), *, supports_location: bool = False) -> tuple[str, ...]:
    """The fields a task needs, in rotation: bound kinds, then operations.

    Deterministic and de-duplicated, so the server-rendered fallback and the
    progressive client never describe different fields for the same graph.
    """
    ordered: dict[str, None] = {}
    for kind in kinds:
        for name in _KIND_FIELDS.get(kind, ()):
            ordered.setdefault(name, None)
    for operation in operations:
        for name in _FIELDS.get(operation, ()):
            if name != "location" or supports_location:
                ordered.setdefault(name, None)
    return tuple(ordered)


def preserve_editor_draft(
    previous: Mapping[str, JsonValue],
    changes: Mapping[str, JsonValue],
    operations: tuple[str, ...],
    kinds: tuple[ResourceKind, ...] = (),
    *,
    supports_location: bool = False,
) -> dict[str, JsonValue]:
    """Keep active automation fields and discard values tied to a changed selection."""
    draft = {
        name: changes[name] if name in changes else previous[name]
        for name in editor_fields(operations, kinds, supports_location=supports_location)
        if name in changes or name in previous
    }
    for selector, dependents in (
        ("platform", ("source", "location")),
        ("scenario", ("targets",)),
        ("web_scenario_id", ("web_targets",)),
    ):
        if selector in changes and draft.get(selector) != previous.get(selector):
            for dependent in dependents:
                if dependent not in changes:
                    draft.pop(dependent, None)
    return draft


def editor_error_field(
    error: ParameterError,
    operations: tuple[str, ...],
    kinds: tuple[ResourceKind, ...] = (),
    *,
    supports_location: bool = False,
) -> str | None:
    """Return a validated error's active field, or use the form summary."""
    active = editor_fields(operations, kinds, supports_location=supports_location)
    return error.field if error.field in active else None


@dataclass(frozen=True)
class LegacyParameters:
    """What a legacy ``AgentTask.payload`` becomes, and what it keeps.

    ``unmapped`` names the keys this mapper deliberately leaves alone: operator
    job settings and the guarded social-brief row keep their own semantics until
    T12 retires them. Nothing is dropped silently.
    """

    scenario_id: int | None = None
    collection: CollectionIntent | None = None
    window: ReadWindow | None = None
    targets: dict[str, list[str]] = field(default_factory=dict)
    digest: DigestParameters | None = None
    authors: tuple[str, ...] = ()
    phrases: tuple[str, ...] = ()
    phrase_match: str = "any"
    unmapped: tuple[str, ...] = ()


_OPERATOR_KEYS = ("mode", "success_hours", "failure_hours", "kind", "pending_setup")
_DATE_KEYS = ("cli_dates", "force_reanalyze", "collect_before_analyze")


def derive_from_legacy_payload(payload: Mapping[str, Any] | None) -> LegacyParameters:
    """Map a legacy payload onto typed parameters, without inventing values."""
    data = dict(payload or {})
    plan = data.get("task_plan") if isinstance(data.get("task_plan"), Mapping) else {}
    collection_raw = plan.get("collection", data.get("collection"))

    collection = None
    if collection_raw is not None:
        try:
            collection = parse_collection_intent({"collection": collection_raw})
        except CollectionIntentError:
            raise ParameterError("invalid_step_parameters") from None

    window = None
    window_raw = plan.get("window")
    if isinstance(window_raw, Mapping):
        try:
            window = ReadWindow.model_validate(dict(window_raw))
        except ValueError:
            raise ParameterError("invalid_step_parameters") from None

    digest = None
    digest_raw = plan.get("digest")
    if isinstance(digest_raw, Mapping):
        try:
            digest = DigestParameters.model_validate(
                {
                    key: digest_raw.get(key)
                    for key in ("period", "group_by", "time_breakdown", "window")
                    if digest_raw.get(key) is not None
                }
            )
        except ValueError:
            raise ParameterError("invalid_step_parameters") from None

    # `keywords_list` is the phrase list of the selection; it belongs to the
    # intent, so it must not appear a second time as an analysis target.
    targets = {}
    for key in ALL_PAYLOAD_PARAMS - {"keywords_list"}:
        values = data.get(key)
        if isinstance(values, (list, tuple)) and values:
            targets[key] = [str(value) for value in values]

    scenario_id = plan.get("scenario_id", data.get("scenario_id"))
    authors = tuple(str(value) for value in data.get("tracked_users") or ())
    phrases = tuple(str(value) for value in data.get("keywords_list") or ())

    known = {"task_plan", "collection", "scenario_id", "tracked_users", "keywords_list", "keywords_match"}
    known.update(ALL_PAYLOAD_PARAMS)
    known.update(_OPERATOR_KEYS)
    known.update(_DATE_KEYS)
    unmapped = tuple(sorted(key for key in data if key not in known))

    return LegacyParameters(
        scenario_id=scenario_id if isinstance(scenario_id, int) else None,
        collection=collection,
        window=window,
        targets=targets,
        digest=digest,
        authors=authors,
        phrases=phrases,
        phrase_match=str(data.get("keywords_match") or "any"),
        unmapped=unmapped,
    )


def plan_requires_paid_model(plan) -> bool:
    """Return True when any step in ``plan`` is authorized to invoke a paid LLM.

    Non-triage LLM steps (e.g. ``social.analyze``) always require payer consent
    when ``dry_run=False``. ``messages.triage`` runs zero-spend deterministic
    classification unless explicitly opted into paid batched calls
    (``allow_paid_model=True`` and ``max_paid_calls > 0``).
    """
    from app.services.execution_plan_contracts import OPERATIONS

    for step in plan.steps:
        op = OPERATIONS.get(step.operation)
        if op is None or not op.llm:
            continue
        if step.operation == "messages.triage":
            raw_params = getattr(step, "parameters", None)
            params = parse_step_parameters("messages.triage", raw_params if isinstance(raw_params, dict) else {})
            if params.paid_classification_enabled():
                return True
            continue
        return True
    return False
