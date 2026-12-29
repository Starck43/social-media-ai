"""Permission-scoped publishing, preview and loading of execution revisions."""

from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import or_, select

from app.core.access_catalog import workspace_grants
from app.core.database import with_db_session
from app.core.permissions import get_current_user, has_permission, permission_scope
from app.core.pii import PIIError, decrypt_pii, encrypt_pii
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
    validate_operation_selection,
)
from app.models import AgentScenario, Platform, Source, User
from app.models.planner.execution_plan import TaskPlanBinding, TaskPlanRevision
from app.services.ai.scenario_schema import compile_scenario_output
from app.services.collection.intent import COLLECTION_ERROR_TEXT, CollectionIntentError, parse_collection_intent
from app.services.execution_plan_contracts import (
    MAX_BINDINGS,
    MAX_STEPS,
    OPERATIONS,
    ExecutionPlan,
    ExecutionPlanError,
    binding_failure,
    parse_execution_plan,
    parse_preview_plan,
)
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerConflict
from app.services.social.connector_authorizations import AuthorizationUnavailable
from app.services.social.telegram_grant_access import source_grant_selection
from app.services.social.vk_connections import VKConnectionDenied, check_canonical_read_access
from app.services.social.vk_task_access import intent_required_methods, plan_required_methods, vk_mode_covers
from app.services.task_parameters import (
    ParameterError,
    parse_step_parameters,
    plan_requires_paid_model,
    social_read_parameters,
)
from app.services.task_plans import parse_task_plan
from app.types import ActionType, SourceType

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


async def _active_scenarios(session, identity, plan, *, validate_types=False):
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
    by_id = {row.id: row for row in rows}
    if validate_types and any(
        (
            step.operation == "web.analyze"
            and step.scenario_id is not None
            and by_id[step.scenario_id].task_type not in {"documents", "general"}
        )
        or (
            step.operation == "crm.read" and step.scenario_id is not None and by_id[step.scenario_id].task_type != "crm"
        )
        for step in plan.steps
    ):
        raise ExecutionPlanError("scenario_unavailable")
    if validate_types:
        for step in plan.steps:
            if step.operation != "crm.read" or step.scenario_id is None:
                continue
            scenario_scope = by_id[step.scenario_id].scope
            if not isinstance(scenario_scope, dict):
                continue
            scenario_crm = scenario_scope.get("crm") if isinstance(scenario_scope.get("crm"), dict) else {}
            scenario_mode = str(scenario_scope.get("crm_mode") or "").strip().lower()
            is_readonly = str(scenario_crm.get("destination") or "").strip().lower() == "preview" or scenario_mode in {
                "duplicates",
                "birthdays",
                "deals_digest",
            }
            crm_params = parse_step_parameters("crm.read", step.parameters)
            if scenario_crm.get("entity_kind") and crm_params.entity_kind != scenario_crm["entity_kind"]:
                raise ExecutionPlanError("invalid_step_parameters")
            if is_readonly and (crm_params.destination != "preview" or not (crm_params.dry_run or plan.dry_run)):
                raise ExecutionPlanError("invalid_step_parameters")
    return rows


def methodology_snapshot_from_scenario(scenario: AgentScenario) -> dict[str, Any]:
    """Build a JSON-serializable methodology snapshot from an AgentScenario row."""
    snapshot = {name: getattr(scenario, name) for name in SCENARIO_FIELDS}
    strategy = scenario.llm_strategy
    snapshot["llm_strategy"] = getattr(strategy, "value", strategy)
    try:
        snapshot["output_schema"] = compile_scenario_output(scenario).schema
    except ValueError:
        raise ExecutionPlanError("invalid_scenario_contract") from None
    return snapshot


def methodology_snapshot_from_draft(
    draft: Any,
    *,
    scenario_id: int,
    scenario_name: str,
    task_type: str,
) -> dict[str, Any]:
    """Build and validate a methodology snapshot from a ScenarioDraft without mutating DB."""
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.services.ai.scenario_schema import ScenarioSchemaError, validate_scenario_values
    from app.types import ScenarioTaskType

    normalized_tt = ScenarioTaskType.normalize(task_type)
    transient = ScenarioBuilder.transient_scenario(draft)
    transient.id = int(scenario_id)
    transient.name = scenario_name
    transient.task_type = normalized_tt
    try:
        validate_scenario_values(
            {
                "output_schema": None,
                "analysis_types": transient.analysis_types,
                "scope": transient.scope,
            }
        )
    except ScenarioSchemaError as error:
        raise ExecutionPlanError(str(error) or "invalid_scenario_contract") from None
    return methodology_snapshot_from_scenario(transient)


def _normalized_comparable_snapshot(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Project a scenario snapshot into a canonical comparable dict for fingerprints & diffs."""
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.types import ScenarioTaskType, ThinkingEffort

    snap = snapshot if isinstance(snapshot, dict) else {}
    content_types = [str(x) for x in (snap.get("content_types") or ()) if x]
    include_media = bool(set(ScenarioBuilder.media_types_for(content_types)) - {"text"})
    effort = ThinkingEffort.normalize(
        snap.get("thinking_effort") or ThinkingEffort.from_llm_strategy(snap.get("llm_strategy"))
    )
    raw_overrides = snap.get("media_overrides") if isinstance(snap.get("media_overrides"), dict) else {}
    media_overrides = {str(k): str(v).strip() for k, v in raw_overrides.items() if v is not None and str(v).strip()}
    text_id = snap.get("text_llm_model_id")
    image_id = snap.get("image_llm_model_id")
    video_id = snap.get("video_llm_model_id")
    return {
        "task_type": ScenarioTaskType.normalize(snap.get("task_type")),
        "thinking_effort": effort,
        "include_media": include_media,
        "analysis_types": sorted(str(x) for x in (snap.get("analysis_types") or ()) if x),
        "scope": snap.get("scope") if isinstance(snap.get("scope"), dict) else {},
        "base_prompt": (snap.get("base_prompt") or "").strip(),
        "media_overrides": media_overrides,
        "summary_prompt": (snap.get("summary_prompt") or "").strip(),
        "max_tokens": snap.get("max_tokens"),
        "model_id": text_id or image_id or video_id,
        "text_llm_model_id": text_id,
        "image_llm_model_id": image_id,
        "video_llm_model_id": video_id,
        "llm_strategy": getattr(snap.get("llm_strategy"), "value", snap.get("llm_strategy")),
    }


def methodology_fingerprint(snapshot: dict[str, Any] | None) -> str:
    """Compute a deterministic SHA-256 fingerprint of a scenario methodology snapshot."""
    normalized = _normalized_comparable_snapshot(snapshot)
    encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def instruction_template_signature(snapshot: dict[str, Any]) -> str:
    """Identify the exact template snapshot shown before a task-local replacement."""
    return hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _plan_with_instruction_template(plan: ExecutionPlan, scenario_id: int | None) -> ExecutionPlan:
    """Replace the instruction reference while keeping operational settings and bindings."""
    plan_dict = plan.model_dump(mode="json")
    steps = plan_dict["steps"]
    if any(not step["operation"].startswith("social.") for step in steps):
        raise ExecutionPlanError("instruction_template_unavailable")
    analysis_steps = [step for step in steps if step["operation"] in {"social.analyze", "social.digest"}]
    social = plan_dict["social_plan"]
    if scenario_id is None:
        if any(step["operation"] == "social.cached" for step in steps):
            raise ExecutionPlanError("instruction_requires_analysis")
        plan_dict["steps"] = [step for step in steps if step not in analysis_steps]
        if social is not None:
            social.pop("scenario_id", None)
            social.pop("pipeline", None)
            social.pop("digest", None)
            social["version"] = 1
    else:
        if not analysis_steps:
            reads = [step for step in steps if step["operation"] == "social.collect"]
            if len(reads) != 1:
                raise ExecutionPlanError("instruction_template_unavailable")
            read_name = reads[0]["name"]
            analysis_name = "analyze" if read_name != "analyze" else "instruction_analysis"
            analysis_steps = [{"name": analysis_name, "operation": "social.analyze", "inputs": {"posts": [read_name]}}]
            steps.extend(analysis_steps)
        for step in analysis_steps:
            step["scenario_id"] = scenario_id
        if social is not None:
            social["scenario_id"] = scenario_id

    candidate = parse_execution_plan(_encode(plan_dict))
    plan_dict["pay_with_own_account"] = plan_requires_paid_model(candidate) and (
        plan.pay_with_own_account or not plan_requires_paid_model(plan)
    )
    return parse_execution_plan(_encode(plan_dict))


def diff_methodology_snapshots(old_snap: dict[str, Any] | None, new_snap: dict[str, Any] | None) -> list[str]:
    """Return ordered human-readable Russian diff tags between two methodology snapshots."""
    old_n = _normalized_comparable_snapshot(old_snap)
    new_n = _normalized_comparable_snapshot(new_snap)
    tags: list[str] = []
    if (
        old_n["base_prompt"] != new_n["base_prompt"]
        or old_n["summary_prompt"] != new_n["summary_prompt"]
        or old_n["media_overrides"] != new_n["media_overrides"]
    ):
        tags.append("промпт")
    if old_n["analysis_types"] != new_n["analysis_types"] or old_n["scope"] != new_n["scope"]:
        tags.append("направления")
    if old_n["include_media"] != new_n["include_media"]:
        tags.append("медиа")
    if (
        old_n["model_id"] != new_n["model_id"]
        or old_n["text_llm_model_id"] != new_n["text_llm_model_id"]
        or old_n["image_llm_model_id"] != new_n["image_llm_model_id"]
        or old_n["video_llm_model_id"] != new_n["video_llm_model_id"]
    ):
        tags.append("модель")
    if old_n["thinking_effort"] != new_n["thinking_effort"]:
        tags.append("глубина")
    return tags


def _primary_scenario_id_from_plan_dict(plan_dict: dict[str, Any] | None) -> int | None:
    if not isinstance(plan_dict, dict):
        return None
    steps = plan_dict.get("steps") or []
    sids = [step.get("scenario_id") for step in steps if isinstance(step, dict) and step.get("scenario_id") is not None]
    if not sids:
        return None
    try:
        return int(sids[-1])
    except (TypeError, ValueError):
        return None


def diff_revisions(prev_def: dict[str, Any] | None, curr_def: dict[str, Any] | None) -> list[str]:
    """Summarize differences between two stored TaskPlanRevision definitions in Russian tags."""
    if not isinstance(curr_def, dict):
        return []
    if not isinstance(prev_def, dict):
        return ["начальная версия"]
    prev_plan = prev_def.get("plan") if isinstance(prev_def.get("plan"), dict) else {}
    curr_plan = curr_def.get("plan") if isinstance(curr_def.get("plan"), dict) else {}
    prev_sid = _primary_scenario_id_from_plan_dict(prev_plan)
    curr_sid = _primary_scenario_id_from_plan_dict(curr_plan)

    tags: list[str] = []
    if prev_sid != curr_sid:
        tags.append("сценарий")
    elif curr_sid is not None:
        prev_snap = ((prev_def.get("methodology") or {}).get("scenarios") or {}).get(str(curr_sid))
        curr_snap = ((curr_def.get("methodology") or {}).get("scenarios") or {}).get(str(curr_sid))
        tags.extend(diff_methodology_snapshots(prev_snap, curr_snap))

    if prev_plan.get("bindings") != curr_plan.get("bindings") or prev_plan.get("social_plan") != curr_plan.get(
        "social_plan"
    ):
        tags.append("источники")
    if prev_plan.get("trigger") != curr_plan.get("trigger"):
        tags.append("расписание")
    prev_params = [
        (s.get("operation"), s.get("parameters")) for s in (prev_plan.get("steps") or []) if isinstance(s, dict)
    ]
    curr_params = [
        (s.get("operation"), s.get("parameters")) for s in (curr_plan.get("steps") or []) if isinstance(s, dict)
    ]
    if prev_params != curr_params and "сценарий" not in tags:
        tags.append("параметры сбора")
    return tags


_REVISION_TEXT_LIMIT = 1800


def _comparison_snapshot(definition: dict[str, Any]) -> dict[str, Any]:
    scenario_id = _primary_scenario_id_from_plan_dict(definition.get("plan"))
    methodology = definition.get("methodology")
    scenarios = methodology.get("scenarios") if isinstance(methodology, dict) else None
    snapshot = scenarios.get(str(scenario_id)) if isinstance(scenarios, dict) and scenario_id is not None else None
    return snapshot if isinstance(snapshot, dict) else {}


def _revision_excerpt(text: str, offset: int) -> str:
    if len(text) <= _REVISION_TEXT_LIMIT:
        return text
    start = min(max(0, offset - 160), len(text) - (_REVISION_TEXT_LIMIT - 2))
    stop = start + _REVISION_TEXT_LIMIT - 2
    return ("…" if start else "") + text[start:stop] + ("…" if stop < len(text) else "")


def _revision_display_text(value: Any, limit: int = 120) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value[: limit + 1].split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _revision_collection_values(social: dict[str, Any]) -> dict[str, str]:
    """Render bounded user-facing collection values from an authorized snapshot."""

    def block(value):
        return value if isinstance(value, dict) else {}

    def option(value, labels):
        return labels.get(value, "") if isinstance(value, str) else ""

    def options(values, labels):
        return ", ".join(label for key, label in labels.items() if isinstance(values, list) and key in values)

    def number(value, limit):
        return str(value) if type(value) is int and 0 <= value <= limit else ""

    def calendar_day(value):
        if not isinstance(value, str) or len(value) != 10:
            return ""
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            return ""

    collection = block(social.get("collection"))
    discovery = block(collection.get("discovery"))
    city = block(discovery.get("city"))
    if not city:
        city = block(collection.get("city"))
    window = block(social.get("window"))
    if not window:
        window = block(collection.get("date_window"))
    phrases = collection.get("queries")
    content = {"posts": "Публикации", "comments": "Комментарии"}
    engagement = {"likes": "Лайки (участники)", "reposts": "Репосты (участники)"}
    match = {"any": "Любая из фраз", "all": "Все фразы"}
    scope = {"selected": "Выбранные источники", "discovery": "Поиск новых источников", "all": "Все источники"}
    windows = {"fixed": "Между датами", "since": "Начиная с", "rolling": "Последние дни"}
    return {
        "Платформы": options(social.get("platforms"), {"vk": "ВКонтакте", "telegram": "Telegram", "max": "MAX"}),
        "Область сбора": option(social.get("source_scope"), scope),
        "Типы контента": options(collection.get("content_types"), content),
        "Данные вовлечённости при сборе": options(collection.get("engagement_types"), engagement),
        "Поисковые фразы": (
            "\n".join(filter(None, map(_revision_display_text, phrases[:5]))) if isinstance(phrases, list) else ""
        ),
        "Совпадение фраз": option(collection.get("queries_match"), match),
        "Город поиска (VK)": _revision_display_text(city.get("name")),
        "Период сбора": option(window.get("type"), windows),
        "Дата начала": calendar_day(window.get("start")),
        "Дата окончания": calendar_day(window.get("end")),
        "Число дней": number(window.get("days"), 365),
        "Лимит сбора": number(collection.get("limit"), 1000),
    }


def _revision_collection_fields(definition: dict[str, Any]) -> dict[str, str]:
    plan = definition.get("plan")
    if not isinstance(plan, dict):
        return {}
    social = plan.get("social_plan")
    if isinstance(social, dict) and social:
        return _revision_collection_values(social)

    steps = plan.get("steps")
    reads = [
        step
        for step in (steps[:MAX_STEPS] if isinstance(steps, list) else ())
        if isinstance(step, dict) and step.get("operation") in ("social.collect", "social.cached")
    ]
    fields = {}
    for index, step in enumerate(reads, 1):
        params = step.get("parameters")
        if isinstance(params, dict):
            # Typed reads get the window and limit from their parameter block.
            social = {"window": params.get("window"), "collection": params.get("collection")}
        else:
            # Older reads use flat Step.window / Step.max_items. The worker's
            # effective limit when max_items is unset is 100 (task_run_social).
            limit = step.get("max_items")
            social = {"window": step.get("window"), "collection": {"limit": 100 if limit is None else limit}}
        for label, value in _revision_collection_values(social).items():
            fields[f"Сбор {index} · {label}" if len(reads) > 1 else label] = value
    return fields


def _revision_source_ids(definition: dict[str, Any]) -> set[int]:
    plan = definition.get("plan")
    social = plan.get("social_plan") if isinstance(plan, dict) else None
    ids = social.get("source_ids") if isinstance(social, dict) else None
    return {item for item in ids[:500] if type(item) is int and item > 0} if isinstance(ids, list) else set()


def revision_comparison(previous: int, prev_def: Any, curr_def: Any) -> dict[str, Any] | None:
    """Compare two authorized adjacent revisions; never expose raw definitions or resource parameters."""
    if not isinstance(prev_def, dict) or not isinstance(curr_def, dict):
        return None
    try:
        tags = diff_revisions(prev_def, curr_def)
        before, after = _comparison_snapshot(prev_def), _comparison_snapshot(curr_def)
    except (AttributeError, TypeError, ValueError):
        return None
    changes = []
    old_prompt = before.get("base_prompt", "")
    new_prompt = after.get("base_prompt", "")
    if isinstance(old_prompt, str) and isinstance(new_prompt, str) and old_prompt != new_prompt:
        offset = next(
            (idx for idx, (a, b) in enumerate(zip(old_prompt, new_prompt)) if a != b),
            min(len(old_prompt), len(new_prompt)),
        )
        changes.append(
            {
                "label": "Текст инструкции",
                "before": _revision_excerpt(old_prompt, offset),
                "after": _revision_excerpt(new_prompt, offset),
            }
        )
    old_fields = _revision_collection_fields(prev_def)
    new_fields = _revision_collection_fields(curr_def)
    for label in dict.fromkeys((*old_fields, *new_fields)):
        old_value, new_value = old_fields.get(label, ""), new_fields.get(label, "")
        if old_value != new_value:
            changes.append({"label": label, "before": old_value or "—", "after": new_value or "—"})
            if "параметры сбора" not in tags:
                tags.append("параметры сбора")
    old_ids, new_ids = _revision_source_ids(prev_def), _revision_source_ids(curr_def)
    if old_ids != new_ids:
        changes.append(
            {
                "label": "Выбранные источники",
                "before": f"Всего: {len(old_ids)} · Убрано: {len(old_ids - new_ids)}",
                "after": f"Всего: {len(new_ids)} · Добавлено: {len(new_ids - old_ids)}",
            }
        )
    result = {"previous": previous, "tags": tags, "changes": changes}
    scenario_name = _revision_display_text(after.get("name")) or _revision_display_text(before.get("name"))
    if scenario_name:
        result["scenario_name"] = scenario_name
    return result


def detect_scenario_drift(
    definition: dict[str, Any] | None,
    live_scenarios: dict[int, AgentScenario],
) -> dict[str, Any] | None:
    """Compare a task's pinned methodology snapshot against the live AgentScenario."""
    if not isinstance(definition, dict):
        return None
    plan_dict = definition.get("plan") if isinstance(definition.get("plan"), dict) else {}
    scenario_id = _primary_scenario_id_from_plan_dict(plan_dict)
    if scenario_id is None:
        return None

    pinned_snap = ((definition.get("methodology") or {}).get("scenarios") or {}).get(str(scenario_id))
    meta = definition.get("revision_meta") if isinstance(definition.get("revision_meta"), dict) else {}
    is_task_override = bool(meta.get("is_task_override") or meta.get("source") == "task_override")
    live = live_scenarios.get(scenario_id)

    if live is None or not bool(getattr(live, "is_active", False)):
        return {
            "scenario_id": scenario_id,
            "scenario_name": str((pinned_snap or {}).get("name") or (live.name if live is not None else "") or ""),
            "scenario_exists": live is not None,
            "scenario_is_active": bool(live and getattr(live, "is_active", False)),
            "is_task_override": is_task_override,
            "drifted": False,
            "show_banner": False,
            "diff_tags": [],
            "diff_summary": "",
            "pinned_fingerprint": methodology_fingerprint(pinned_snap),
            "live_fingerprint": "",
        }

    live_snap = methodology_snapshot_from_scenario(live)
    diff_tags = diff_methodology_snapshots(pinned_snap, live_snap)
    return {
        "scenario_id": scenario_id,
        "scenario_name": str(live.name or ""),
        "scenario_exists": True,
        "scenario_is_active": True,
        "is_task_override": is_task_override,
        "drifted": bool(diff_tags),
        "show_banner": bool(diff_tags) and not is_task_override,
        "diff_tags": diff_tags,
        "diff_summary": ", ".join(diff_tags),
        "pinned_fingerprint": methodology_fingerprint(pinned_snap),
        "live_fingerprint": methodology_fingerprint(live_snap),
    }


def _revision_origin_label(meta: dict[str, Any] | None, revision: int) -> str:
    if not isinstance(meta, dict):
        return "правка в задаче"
    source = str(meta.get("source") or "").strip().lower()
    if source in {"scenario_sync", "scenario_update", "scenario_template"}:
        return "сценарий"
    if source == "query_edit":
        return "изменение запросов"
    if source == "agent":
        return "агент"
    if source == "rollback":
        rb = meta.get("rolled_back_from")
        return f"откат к v{rb}" if rb else "откат"
    if source == "scenario_detach":
        return "сценарий удалён"
    return "правка в задаче"


def _pin_methodology(rows, *, overrides: dict[int, dict[str, Any]] | None = None):
    snapshots = {}
    override_map = overrides or {}
    for scenario in rows:
        if scenario.id in override_map:
            snapshots[str(scenario.id)] = override_map[scenario.id]
        else:
            snapshots[str(scenario.id)] = methodology_snapshot_from_scenario(scenario)
    return {"renderer_version": 1, "scenarios": snapshots}


def _revision_definition(
    plan,
    scenarios,
    *,
    methodology_overrides: dict[int, dict[str, Any]] | None = None,
):
    data = plan.model_dump(mode="json")
    parse_execution_plan(_encode(data))
    return _encode({"plan": data, "methodology": _pin_methodology(scenarios, overrides=methodology_overrides)})


def validate_authored_parameters(plan):
    """Apply authoring validation without reinterpreting previously stored revisions."""
    if any(step.operation == "social.digest" for step in plan.steps):
        raise ExecutionPlanError("legacy_digest_step_read_only")
    if plan.social_plan is not None:
        try:
            social_read_parameters(plan.social_plan)
        except ParameterError as error:
            raise ExecutionPlanError(error.code) from None


async def validate_plan_payer(session, plan, owner_id):
    """A paid revision can draw only on its current task owner's account."""
    from sqlalchemy.orm import selectinload

    from app.core.config import settings
    from app.models import PersonalBillingAccount, TenantUser

    if not plan_requires_paid_model(plan) or plan.dry_run:
        return None
    if not plan.pay_with_own_account:
        raise ExecutionPlanError("payer_consent_required")
    owner = await session.scalar(
        select(User)
        .join(TenantUser, TenantUser.user_id == User.id)
        .where(
            User.id == owner_id,
            User.is_active.is_(True),
            TenantUser.tenant_id == current_tenant_id(),
            TenantUser.channel == "web",
            TenantUser.is_active.is_(True),
        )
        .options(selectinload(User.role))
        .with_for_update(read=True)
    )
    if owner is None:
        raise ExecutionPlanError("payer_unavailable")
    if not settings.PERSONAL_BILLING_ENABLED or owner.is_superuser:
        return owner_id
    account = await session.scalar(
        select(PersonalBillingAccount.id)
        .where(
            PersonalBillingAccount.user_id == owner_id,
            PersonalBillingAccount.is_active.is_(True),
            PersonalBillingAccount.configured_at.is_not(None),
        )
        .with_for_update(read=True)
    )
    if account is None:
        raise ExecutionPlanError("payer_unavailable")
    return owner_id


@asynccontextmanager
async def social_resource_scope(session, owner_id, identity, plan):
    """Use only an owner-authored social graph for delegated resource resolution.

    Do not inherit this scope for model dispatch, correspondence or general tools.
    """
    if identity[1] == owner_id or not all(step.operation.startswith("social.") for step in plan.steps):
        yield identity
        return
    if any(binding.selection().kind != ResourceKind.SOCIAL_SOURCE for binding in plan.bindings):
        raise ExecutionPlanError("resource_unavailable")
    owner = await session.scalar(select(User).where(User.id == owner_id, User.is_active.is_(True)))
    if owner is None:
        raise ExecutionPlanError("resource_unavailable")
    with permission_scope(owner):
        owner_identity = await task_service._actor(session, ActionType.VIEW, member_channel="web")
    with permission_scope(owner, member_grants=workspace_grants(owner_identity[2])):
        yield owner_identity


def admitted_selection(raw):
    """Restore a secret-free selection from the encrypted admission snapshot."""
    return ResourceSelection(
        kind=ResourceKind(raw["kind"]),
        resource_id=raw["resource_id"],
        path=raw.get("path"),
        credential_pin=read_credential_pin(raw, admission=True),
    )


async def _resolve(session, identity, capability, selection, *, operation=None):
    return await resolve_task_resource(
        session,
        tenant_id=identity[0],
        actor_id=identity[1],
        capability_id=capability,
        direction=Direction.READ,
        selection=selection,
        canonical_vk=True,
        operation=operation,
    )


_DEFAULT_RESOLVE = _resolve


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
            Source.available_for_task_binding(identity[0]),
            Source.source_type != SourceType.SEARCH,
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
    from app.services.collection.intent import platform_collection

    parameters = step.parameters or {}
    try:
        block = platform_collection(parameters, "vk")
        if "search_platforms" in parameters and "vk" not in parameters["search_platforms"]:
            block = {**block, "queries": []}
        intent = parse_collection_intent({"collection": block})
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


async def validate_social_scope(session, identity, task_id, plan, step):
    """Verify inferred provider scope against authorized rows, including on scheduled replay."""
    params = step.parameters or {}
    if step.operation not in {"social.collect", "social.cached"} or not step.bindings:
        return
    requested = params.get("search_platforms")
    bindings = [b for b in plan.bindings if b.name in step.bindings]
    rows = {
        s.id: s
        for s in await session.scalars(
            select(Source).where(Source.tenant_id == identity[0], Source.id.in_([b.resource_id for b in bindings]))
        )
    }
    found = set()
    for binding in bindings:
        source = rows.get(binding.resource_id)
        if source is None:
            raise ExecutionPlanError("resource_unavailable")
        provider = task_capabilities.CAPABILITIES[binding.capability].provider
        technical = source.source_type == SourceType.SEARCH and source.external_id.startswith("discovery:")
        if technical:
            expected = f"discovery:{identity[1]}:{task_id}"
            grant = binding.selection().telegram_grant
            if grant:
                expected += f":{grant.grant_id}:{grant.authorization_revision}"
            if (
                step.operation != "social.collect"
                or source.external_id != expected
                or source.owner_user_id != identity[1]
                or provider not in (requested or ())
                or provider in found
                or (source.params or {}).get("query")
            ):
                raise ExecutionPlanError("resource_unavailable")
            found.add(provider)
        elif requested is not None and (source.source_type == SourceType.SEARCH or provider in requested):
            raise ExecutionPlanError("invalid_step_parameters")
    if set(requested or ()) != found:
        raise ExecutionPlanError("invalid_step_parameters")


async def _validate_resources(session, identity, plan, *, task_id=None):
    from app.services.task_run_effect_preview import effect_preview_resources

    # Shared by draft preview, publication, admission and revision restore.
    with effect_preview_resources(plan):
        resources = await _validate_plan_resources(session, identity, plan)
        for step in plan.steps:
            await validate_social_scope(session, identity, task_id, plan, step)
        return resources


async def _validate_plan_resources(session, identity, plan):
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
    bindings_by_name = {binding.name: binding for binding in plan.bindings}
    for step in plan.steps:
        if step.operation == "crm.read":
            from app.integrations.bitrix24.crm_read import READ_OPERATIONS

            crm_params = parse_step_parameters("crm.read", step.parameters)
            step_bindings = [bindings_by_name[name] for name in step.bindings if name in bindings_by_name]
            bound_ids = {b.resource_id for b in step_bindings if b.selection().kind == ResourceKind.CRM}
            if crm_params.connection not in bound_ids:
                raise ExecutionPlanError("invalid_step_parameters")
            for b in step_bindings:
                op_name = b.capability[len("bitrix24.") :] if b.capability.startswith("bitrix24.") else ""
                spec = READ_OPERATIONS.get(op_name)
                if spec is None or spec.kind != crm_params.entity_kind:
                    raise ExecutionPlanError("invalid_step_parameters")
            if crm_params.destination == "contact_core":
                needed = ActionType.VIEW if (crm_params.dry_run or plan.dry_run) else ActionType.CREATE
                if not _permits(identity, "contact", needed):
                    raise ExecutionPlanError("sink_unavailable")
    for step in plan.steps:
        if step.operation == "messages.read_connected":
            from app.services.task_run_correspondence import account_scope

            if not _permits(identity, "unifiedmessage", ActionType.VIEW):
                raise ExecutionPlanError("resource_unavailable")
            await account_scope(session, identity[0], identity[1], step)
    if any(step.operation.startswith("web.") for step in plan.steps):
        if not _permits(identity, "source", ActionType.VIEW):
            raise ExecutionPlanError("resource_unavailable")
        if any(step.operation == "web.analyze" for step in plan.steps) and not _permits(
            identity, "source", ActionType.ANALYZE
        ):
            raise ExecutionPlanError("source_analysis_denied")
        if any(
            step.operation == "web.fetch" and parse_step_parameters(step.operation, step.parameters).save_evidence
            for step in plan.steps
        ) and not _permits(identity, "source", ActionType.CREATE):
            raise ExecutionPlanError("resource_unavailable")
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

    async def _plan_step_resolver(
        sess,
        *,
        tenant_id,
        actor_id,
        capability_id,
        direction,
        selection,
        canonical_vk=True,
        allow_expired_vk=False,
        operation=None,
        task_kind=None,
        operation_specs=None,
    ):
        if _resolve is _DEFAULT_RESOLVE:
            return await _resolve(sess, identity, capability_id, selection, operation=operation)
        return await _resolve(sess, identity, capability_id, selection)

    validated_by_name: dict[str, ScopedResource] = {}
    for step in plan.steps:
        if not step.bindings or step.operation not in task_capabilities.OPERATION_SPECS:
            continue
        step_bindings = [bindings_by_name[name] for name in step.bindings if name in bindings_by_name]
        check = await validate_operation_selection(
            session,
            tenant_id=identity[0],
            actor_id=identity[1],
            operation=step.operation,
            bindings=step_bindings,
            direction=Direction.READ,
            canonical_vk=True,
            require_name=True,
            resolver=_plan_step_resolver,
        )
        if not check.runnable:
            failed = check.failed_binding if check.failed_binding is not None else step_bindings[0]
            raise binding_failure(check.issue or ResolutionIssue.UNAVAILABLE, failed.capability, failed.selection())
        for step_binding, res in zip(step_bindings, check.resources, strict=True):
            validated_by_name[step_binding.name] = res

    for binding in plan.bindings:
        selection = binding.selection()
        resource = validated_by_name.get(binding.name)
        if resource is None:
            resource = await _resolve(session, identity, binding.capability, selection)
            if isinstance(resource, ResolutionIssue):
                raise binding_failure(resource, binding.capability, selection)
        capability = task_capabilities.CAPABILITIES.get(binding.capability)
        pin = selection.credential_pin
        if capability is not None and capability.provider == "vk" and isinstance(pin, VKCredentialPin):
            required = binding_methods.get(binding.name, frozenset())
            if required:
                if not vk_mode_covers(pin.selection.mode, required):
                    raise ExecutionPlanError("population_auth_required")
                # Mode alone is not a method or scope grant. Check every method
                # needed by the bound step before allowing a refresh attempt.
                access = await check_canonical_read_access(
                    pin.selection, tenant_id=identity[0], actor_id=identity[1], required_methods=required
                )
                if not access.allowed:
                    raise ExecutionPlanError("resource_unavailable")
        resolved.append(resource)
    return tuple(resolved)


def _binding_values(binding):
    kind = task_capabilities.CAPABILITIES[binding.capability].kind
    return {
        "kind": kind.value,
        "source_id": binding.resource_id if kind == ResourceKind.SOCIAL_SOURCE else None,
        "connection_id": (
            binding.resource_id
            if kind in {ResourceKind.MAIL_FOLDER, ResourceKind.DISK_FOLDER, ResourceKind.CRM}
            else None
        ),
    }


async def _parse_preview_plan_for_actor(session, identity, raw_json: str) -> tuple[ExecutionPlan, bool]:
    """Expand VK, Telegram, or combined social_plan drafts into an explicit graph."""
    from app.services.execution_plan_contracts import Binding, _check_plan_size, _unexpected_paths, map_social_plan
    from app.services.task_plans import parse_task_plan, task_plan_block

    _check_plan_size(raw_json)
    try:
        draft = json.loads(raw_json)
    except (ValueError, TypeError, RecursionError):
        raise ExecutionPlanError("invalid_execution_plan") from None

    if not isinstance(draft, dict) or draft.keys() != {"social_plan"}:
        return parse_preview_plan(raw_json)

    raw = draft["social_plan"]
    if not isinstance(raw, dict):
        raise ExecutionPlanError("invalid_social_draft")
    try:
        social = parse_task_plan(raw)
    except ValueError:
        raise ExecutionPlanError("invalid_social_draft") from None

    if social.platforms == ("vk",) and social.source_scope == "selected":
        return parse_preview_plan(raw_json)

    supported = {"vk", "telegram"}
    if (
        not social.platforms
        or not set(social.platforms).issubset(supported)
        or social.pipeline is not None
        or not isinstance(raw.get("window"), dict)
        or not isinstance(raw.get("trigger"), dict)
        or (social.trigger.type == "schedule" and not social.trigger.timezone)
        or _unexpected_paths(raw, task_plan_block(social))
    ):
        raise ExecutionPlanError("invalid_social_draft")

    if "vk" in social.platforms and social.vk_access is None:
        raise ExecutionPlanError("invalid_social_draft")

    bindings_list: list[Binding] = []
    if social.source_scope == "all":
        resources = await _dynamic_sources(session, identity, social)
        for index, resource in enumerate(resources, 1):
            sel = resource.selection
            if resource.capability_id == "vk.posts.read" and sel.vk_access is not None:
                bindings_list.append(
                    Binding(
                        name=f"src_{index}",
                        capability="vk.posts.read",
                        resource_id=sel.resource_id,
                        vk_access=sel.vk_access.to_dict(),
                    )
                )
            elif resource.capability_id == "telegram.session.read" and sel.telegram_grant is not None:
                bindings_list.append(
                    Binding(
                        name=f"src_{index}",
                        capability="telegram.session.read",
                        resource_id=sel.resource_id,
                        telegram_grant=(sel.telegram_grant.grant_id, sel.telegram_grant.authorization_revision),
                    )
                )
        raw_expanded = {**raw, "source_scope": "selected", "source_ids": [b.resource_id for b in bindings_list]}
    else:
        if not social.source_ids or len(social.source_ids) != len(raw.get("source_ids") or []):
            raise ExecutionPlanError("invalid_social_draft")
        rows = (
            await session.execute(
                select(Source, Platform.platform_type)
                .join(Platform, Platform.id == Source.platform_id)
                .where(
                    Source.id.in_(social.source_ids),
                    Source.tenant_id == identity[0],
                    Source.is_active.is_(True),
                    Platform.is_active.is_(True),
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        by_id = {source.id: (source, ptype) for source, ptype in rows}
        for index, source_id in enumerate(social.source_ids, 1):
            entry = by_id.get(source_id)
            if entry is None:
                raise ExecutionPlanError("resource_unavailable")
            source, ptype = entry
            from app.utils.enum_helpers import get_enum_value

            pname = str(get_enum_value(ptype) or "").lower()
            if pname not in social.platforms:
                raise ExecutionPlanError("invalid_social_draft")
            if pname == "vk":
                if social.vk_access is None:
                    raise ExecutionPlanError("invalid_social_draft")
                bindings_list.append(
                    Binding(
                        name=f"src_{index}",
                        capability="vk.posts.read",
                        resource_id=source.id,
                        vk_access=social.vk_access.to_dict(),
                    )
                )
            elif pname == "telegram":
                try:
                    grant = source_grant_selection(source)
                except (AuthorizationUnavailable, ValueError):
                    raise ExecutionPlanError("telegram_grant_required") from None
                bindings_list.append(
                    Binding(
                        name=f"src_{index}",
                        capability="telegram.session.read",
                        resource_id=source.id,
                        telegram_grant=(grant.grant_id, grant.authorization_revision),
                    )
                )
            else:
                raise ExecutionPlanError("unsupported_capability")
        raw_expanded = raw

    if not bindings_list:
        raise ExecutionPlanError("no_authorized_sources")

    analyze = social.scenario_id is not None
    plan = map_social_plan(
        {"task_plan": raw_expanded, "collect_before_analyze": analyze},
        job_type="analyze" if analyze else "collect",
        bindings=tuple(bindings_list),
    )
    return parse_execution_plan(plan.model_dump_json()), True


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
        if not (_permits(identity, "plannertask", ActionType.UPDATE) and task.owner_user_id == identity[1]):
            raise PermissionError("task_update_denied")
        plan, expanded = await _parse_preview_plan_for_actor(session, identity, raw_json)
        validate_authored_parameters(plan)
        rows = await _active_scenarios(session, identity, plan, validate_types=True)
        await _validate_resources(session, identity, plan, task_id=task_id)
        _revision_definition(plan, rows)
        from app.services.task_run_operations import OPERATIONS as runtime_operations

        unavailable = sorted({step.operation for step in plan.steps} - runtime_operations.keys())
        reasons = list(unavailable)
        from app.services.task_run_worker import validate_runtime_plan

        if not unavailable:
            try:
                validate_runtime_plan(plan)
                from app.services.web_research import web_research_service

                await web_research_service.check_plan_access(session, identity, plan)
            except ExecutionPlanError as error:
                reasons.append(str(error))
        try:
            await validate_plan_payer(session, plan, task.owner_user_id)
        except ExecutionPlanError as error:
            reasons.append(str(error))
        return {
            **({"execution_plan": plan.model_dump(mode="json", exclude_none=True)} if expanded else {}),
            "runnable": not reasons,
            "unavailable_reasons": reasons,
            "unavailable_operations": unavailable,
            "payer_required": plan_requires_paid_model(plan),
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
        self,
        task_id: int,
        expected_version: int,
        raw_json: str,
        session=None,
        *,
        require_runnable: bool = False,
        methodology_overrides: dict[int, dict[str, Any]] | None = None,
        revision_meta: dict[str, Any] | None = None,
    ) -> PlanReference:
        identity = await task_service._actor(session, ActionType.UPDATE)
        if not _permits(identity, "plannertask", ActionType.UPDATE):
            raise PermissionError("task_update_denied")
        task = await task_service._task(session, task_id, identity, lock=True)
        if task.owner_user_id != identity[1]:
            raise PermissionError("task_update_denied")
        task_service._editable(task, expected_version)
        plan = parse_execution_plan(raw_json)
        if require_runnable or plan.effect_preview is not None or plan.effect_rehearsal is not None:
            from app.services.task_run_worker import validate_runtime_plan

            validate_authored_parameters(plan)
            validate_runtime_plan(plan)
            from app.services.web_research import web_research_service

            await web_research_service.check_plan_access(session, identity, plan)
        rows = await _active_scenarios(session, identity, plan, validate_types=True)
        await _validate_resources(session, identity, plan, task_id=task_id)
        previous = await self._revision(session, task)
        revision = 1 if previous is None else previous.revision + 1
        # Publishing collection edits (including chat and API) must not implicitly
        # sync a live template over the task's saved instruction.
        if (
            previous
            and methodology_overrides is None
            and rows
            and all(step.operation.startswith("social.") for step in plan.steps)
        ):
            old = json.loads(decrypt_pii(previous.definition_encrypted))
            pins = (old.get("methodology") or {}).get("scenarios") or {}
            methodology_overrides = {row.id: pins[str(row.id)] for row in rows if str(row.id) in pins}
            if methodology_overrides and (old.get("revision_meta") or {}).get("is_task_override"):
                revision_meta = {**(revision_meta or {}), "is_task_override": True}
        definition = json.loads(_revision_definition(plan, rows, methodology_overrides=methodology_overrides))
        if revision_meta is not None:
            definition["revision_meta"] = revision_meta
        if require_runnable or plan.pay_with_own_account:
            definition["payer_user_id"] = await validate_plan_payer(session, plan, task.owner_user_id)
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
        if task.owner_user_id != identity[1]:
            # No connection/account identifiers, pins or catalog settings in shared inspection.
            plan_data = {"steps": [{"name": step.name, "operation": step.operation} for step in plan.steps]}
        for binding in plan_data.get("bindings") or []:
            if isinstance(binding, dict) and isinstance(binding.get("credential_pin"), dict):
                pin = binding["credential_pin"]
                binding["credential_pin"] = {
                    k: v for k, v in pin.items() if k in {"kind", "connection_id", "grant_id", "account_id"}
                }
        scenarios: list[dict[str, object]] = []
        if task.owner_user_id == identity[1] and _permits(identity, "agentscenario", ActionType.VIEW):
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
        # Existing read-only preflight may resolve the viewer's own resources.
        # Admission itself is locked separately by authorize_task_run.
        task = await task_service._task(session, task_id, identity)
        runner = await task_service.can_run(session, task, identity)
        stored = await self._revision(session, task)
        if (
            stored is None
            or type(expected_revision) is not int
            or stored.revision != expected_revision
            # Reversal keeps immutable revisions and receipts for history only.
            or task.recurrence_source == "legacy_agent"
            or task.status in {"done", "cancelled"}
        ):
            raise ExecutionPlanError("plan_revision_unavailable")
        if scheduled:
            if stored.scheduled_principal_id is None:
                raise ExecutionPlanError("schedule_unavailable")
            if stored.scheduled_principal_id != identity[1]:
                from app.models.planner import TaskTrigger

                # A delegated runner can arm only the owner's unchanged published
                # schedule. A caller-supplied principal is never sufficient.
                if (
                    not runner
                    or stored.scheduled_principal_id != task.owner_user_id
                    or not await session.scalar(
                        select(TaskTrigger.id).where(
                            TaskTrigger.tenant_id == task.tenant_id,
                            TaskTrigger.task_id == task.id,
                            TaskTrigger.revision == stored.revision,
                            TaskTrigger.principal_id == identity[1],
                            TaskTrigger.enabled.is_(True),
                        )
                    )
                ):
                    raise PermissionError("scheduled_principal_unavailable")
        definition = json.loads(decrypt_pii(stored.definition_encrypted))
        plan = parse_execution_plan(_encode(definition["plan"]))
        from app.services.web_research import web_research_service

        await web_research_service.check_plan_access(session, identity, plan)
        payer = None
        if "payer_user_id" in definition or plan.pay_with_own_account:
            if not runner and identity[1] != task.owner_user_id:
                raise PermissionError("task_run_denied")
            payer = await validate_plan_payer(session, plan, task.owner_user_id)
            if definition.get("payer_user_id") != payer:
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
        resource_owner = task.owner_user_id if runner else identity[1]
        async with social_resource_scope(session, resource_owner, identity, plan) as resource_identity:
            resources = await _validate_resources(session, resource_identity, plan, task_id=task_id)
        return AdmissionPlan(
            PlanReference(task.id, stored.revision, task.version),
            plan,
            _encode(definition["methodology"]),
            resources,
            payer,
        )

    @staticmethod
    async def _align_trigger_for_revision(
        session,
        task,
        *,
        old_revision: int,
        new_revision: int,
        plan: ExecutionPlan,
        principal_id: int | None,
    ) -> None:
        from app.models.planner import TaskTrigger

        trigger = await session.scalar(
            select(TaskTrigger)
            .where(TaskTrigger.tenant_id == task.tenant_id, TaskTrigger.task_id == task.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if trigger is None:
            return
        previous_schedule = (trigger.cron_expression, trigger.timezone_name)
        # Cursor evidence belongs only to the original immutable revision.
        trigger.search_hold = trigger.search_from = None
        trigger.revision = new_revision
        if plan.trigger.type == "schedule":
            trigger.cron_expression = plan.trigger.cron
            trigger.timezone_name = plan.trigger.timezone
            if principal_id is not None:
                trigger.principal_id = principal_id
            if trigger.enabled and previous_schedule != (plan.trigger.cron, plan.trigger.timezone):
                from app.services.task_run_triggers import _next_occurrence, schedule_cutoff

                due = _next_occurrence(plan.trigger.cron, plan.trigger.timezone, datetime.now(timezone.utc))
                cutoff = schedule_cutoff(task)
                if cutoff is not None and due > cutoff:
                    raise ExecutionPlanError("schedule_deadline_elapsed")
                trigger.next_due_at = due
        else:
            trigger.enabled = False
            trigger.next_due_at = None

    @with_db_session
    async def sync_scenario_to_tasks(
        self,
        scenario_id: int,
        task_ids: list[int] | None = None,
        *,
        source: str = "scenario_sync",
        allow_override_reset: bool = True,
        session=None,
    ) -> dict[str, Any]:
        """Publish a new TaskPlanRevision for selected active tasks using this scenario.

        Respects each task's update permission and payer model eligibility. Never
        silently degrades a model or fails the whole batch when one task is skipped.
        """
        from app.models import Tenant
        from app.models.planner import Task
        from app.services.ai.scenario_models import check_scenario_models_eligible
        from app.services.workspace.task_hub import OPEN_STATUSES

        identity = await task_service._actor(session, ActionType.VIEW)
        if not _permits(identity, "agentscenario", ActionType.VIEW):
            raise PermissionError("scenario_view_denied")

        scenario = await session.scalar(
            select(AgentScenario)
            .where(
                AgentScenario.tenant_id == identity[0],
                AgentScenario.id == int(scenario_id),
                AgentScenario.is_active.is_(True),
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if scenario is None:
            raise ExecutionPlanError("scenario_unavailable")

        new_snapshot = methodology_snapshot_from_scenario(scenario)
        tenant_plan = await session.scalar(select(Tenant.plan).where(Tenant.id == identity[0]))
        actor_user = get_current_user()
        actor_username = str(getattr(actor_user, "username", "") or "")

        stmt = (
            select(Task)
            .where(
                Task.tenant_id == identity[0],
                Task.status.in_(OPEN_STATUSES),
                Task.deleted_at.is_(None),
                task_service.visibility(identity[1], identity[2]),
            )
            .order_by(Task.id)
            .with_for_update()
        )
        if task_ids is not None:
            clean_ids = sorted({int(tid) for tid in task_ids if isinstance(tid, int) and tid > 0})
            if not clean_ids:
                return {"scenario_id": int(scenario_id), "synced": [], "skipped": [], "unchanged": []}
            stmt = stmt.where(Task.id.in_(clean_ids))

        tasks = list((await session.scalars(stmt)).all())
        can_update_tasks = _permits(identity, "plannertask", ActionType.UPDATE)

        synced: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        unchanged: list[dict[str, Any]] = []

        for task in tasks:
            title = (task_service.project(task).title or "").strip() or f"Задача #{task.id}"
            stored = await self._revision(session, task)
            if stored is None:
                continue
            try:
                raw_def = json.loads(decrypt_pii(stored.definition_encrypted))
                plan = parse_execution_plan(_encode(raw_def["plan"]))
            except (ExecutionPlanError, PIIError, ValueError, KeyError, TypeError):
                skipped.append(
                    {
                        "task_id": task.id,
                        "title": title,
                        "reason": "invalid_execution_plan",
                        "reason_label": "План задачи не может быть обновлён",
                    }
                )
                continue

            if not any(step.scenario_id == int(scenario_id) for step in plan.steps):
                continue

            if not can_update_tasks or task.owner_user_id != identity[1]:
                skipped.append(
                    {
                        "task_id": task.id,
                        "title": title,
                        "reason": "permission_denied",
                        "reason_label": "Нет прав на изменение задачи",
                    }
                )
                continue

            payer_id = task.owner_user_id
            eligible, reason_code = await check_scenario_models_eligible(
                session,
                model_ids=(
                    scenario.text_llm_model_id,
                    scenario.image_llm_model_id,
                    scenario.video_llm_model_id,
                ),
                user_id=payer_id,
                tenant_plan=tenant_plan,
            )
            if not eligible:
                skipped.append(
                    {
                        "task_id": task.id,
                        "title": title,
                        "reason": reason_code or "model_not_accessible_to_payer",
                        "reason_label": "Новая модель недоступна плательщику задачи",
                    }
                )
                continue

            old_scenarios = (raw_def.get("methodology") or {}).get("scenarios") or {}
            old_snap = old_scenarios.get(str(scenario.id))
            old_meta = raw_def.get("revision_meta") if isinstance(raw_def.get("revision_meta"), dict) else {}
            was_override = bool(old_meta.get("is_task_override") or old_meta.get("source") == "task_override")
            diff_tags = diff_methodology_snapshots(old_snap, new_snapshot)

            if not diff_tags and not (allow_override_reset and was_override):
                unchanged.append({"task_id": task.id, "title": title, "revision": int(stored.revision)})
                continue

            new_scenarios = dict(old_scenarios)
            new_scenarios[str(scenario.id)] = new_snapshot
            new_def: dict[str, Any] = {
                "plan": raw_def["plan"],
                "methodology": {"renderer_version": 1, "scenarios": new_scenarios},
                "revision_meta": {
                    "source": source,
                    "is_task_override": False,
                    "actor_user_id": identity[1],
                    "actor_username": actor_username,
                    "scenario_id": int(scenario.id),
                    "diff_tags": diff_tags,
                },
            }
            if raw_def.get("payer_user_id") is not None:
                new_def["payer_user_id"] = raw_def["payer_user_id"]

            new_revision = int(stored.revision) + 1
            encrypted = encrypt_pii(_encode(new_def))
            async with session.begin_nested():
                session.add(
                    TaskPlanRevision(
                        tenant_id=task.tenant_id,
                        task_id=task.id,
                        revision=new_revision,
                        scheduled_principal_id=(
                            stored.scheduled_principal_id if plan.trigger.type == "schedule" else None
                        ),
                        definition_encrypted=encrypted,
                    )
                )
                await session.flush()
                session.add_all(
                    TaskPlanBinding(
                        tenant_id=task.tenant_id,
                        task_id=task.id,
                        revision=new_revision,
                        name=binding.name,
                        **_binding_values(binding),
                    )
                    for binding in plan.bindings
                )
                await self._align_trigger_for_revision(
                    session,
                    task,
                    old_revision=int(stored.revision),
                    new_revision=new_revision,
                    plan=plan,
                    principal_id=stored.scheduled_principal_id,
                )
                task.version += 1
                await session.flush()

            synced.append(
                {
                    "task_id": task.id,
                    "title": title,
                    "revision": new_revision,
                    "task_version": task.version,
                    "diff_tags": diff_tags,
                }
            )

        return {
            "scenario_id": int(scenario_id),
            "synced": synced,
            "skipped": skipped,
            "unchanged": unchanged,
        }

    @with_db_session
    async def sync_task_scenario(
        self,
        task_id: int,
        *,
        expected_version: int | None = None,
        source: str = "scenario_sync",
        session=None,
    ) -> dict[str, Any]:
        """Sync one task's pinned methodology snapshot to the latest active AgentScenario."""
        identity = await task_service._actor(session, ActionType.UPDATE)
        if not _permits(identity, "plannertask", ActionType.UPDATE):
            raise PermissionError("task_update_denied")
        if not _permits(identity, "agentscenario", ActionType.VIEW):
            raise PermissionError("scenario_view_denied")
        task = await task_service._task(session, task_id, identity, lock=True)
        if task.owner_user_id != identity[1]:
            raise PermissionError("task_update_denied")
        if expected_version is not None:
            task_service._editable(task, expected_version)
        elif task.status in {"done", "cancelled"}:
            raise ExecutionPlanError("plan_revision_unavailable")

        stored = await self._revision(session, task)
        if stored is None:
            raise ExecutionPlanError("plan_revision_unavailable")
        raw_def = json.loads(decrypt_pii(stored.definition_encrypted))
        scenario_id = _primary_scenario_id_from_plan_dict(raw_def.get("plan"))
        if scenario_id is None:
            raise ExecutionPlanError("scenario_unavailable")

        batch = await self.sync_scenario_to_tasks(
            scenario_id,
            task_ids=[task.id],
            source=source,
            allow_override_reset=True,
            session=session,
        )
        if batch["skipped"]:
            raise ExecutionPlanError(batch["skipped"][0]["reason"])
        if batch["synced"]:
            return {"status": "synced", **batch["synced"][0], "scenario_id": scenario_id}
        return {
            "status": "unchanged",
            "task_id": task.id,
            "revision": int(stored.revision),
            "task_version": task.version,
            "scenario_id": scenario_id,
            "diff_tags": [],
        }

    async def _instruction_template_context(self, session, task_id, scenario_id, *, expected_version=None):
        from app.types import ScenarioTaskType

        updating = expected_version is not None
        identity = await task_service._actor(session, ActionType.UPDATE if updating else ActionType.VIEW)
        if not _permits(identity, "plannertask", ActionType.UPDATE):
            raise PermissionError("task_update_denied")
        if not _permits(identity, "agentscenario", ActionType.VIEW):
            raise PermissionError("scenario_view_denied")
        task = await task_service._task(session, task_id, identity, lock=updating)
        if task.owner_user_id != identity[1]:
            raise PermissionError("task_update_denied")
        task_service._editable(task, expected_version if updating else task.version)
        stored = await self._revision(session, task)
        if stored is None:
            raise ExecutionPlanError("plan_revision_unavailable")
        definition = json.loads(decrypt_pii(stored.definition_encrypted))
        plan = parse_execution_plan(_encode(definition["plan"]))
        candidate = _plan_with_instruction_template(plan, scenario_id)
        snapshot = None
        if not _permits(identity, "source", ActionType.VIEW):
            raise PermissionError("source_view_denied")
        if scenario_id is not None:
            if type(scenario_id) is not int or scenario_id <= 0:
                raise ExecutionPlanError("scenario_unavailable")
            if not _permits(identity, "source", ActionType.ANALYZE):
                raise PermissionError("source_analysis_denied")
            rows = await _active_scenarios(session, identity, candidate, validate_types=True)
            template = next(row for row in rows if row.id == scenario_id)
            if ScenarioTaskType.normalize(template.task_type) != ScenarioTaskType.SOCIAL.value:
                raise ExecutionPlanError("scenario_unavailable")
            snapshot = methodology_snapshot_from_scenario(template)
        return identity, task, stored, definition, candidate, snapshot

    @with_db_session
    async def preview_instruction_template(self, task_id: int, *, scenario_id: int | None, session=None) -> dict:
        """Read the draft settings and preconditions without publishing a revision."""
        _, task, stored, _, _, snapshot = await self._instruction_template_context(session, task_id, scenario_id)
        return {
            "task_id": task.id,
            "task_version": task.version,
            "revision": int(stored.revision),
            "scenario_id": scenario_id,
            "template_signature": instruction_template_signature(snapshot) if snapshot is not None else None,
            "methodology": snapshot,
        }

    @with_db_session
    async def apply_instruction_template(
        self,
        task_id: int,
        *,
        scenario_id: int | None,
        expected_version: int,
        expected_template_signature: str | None,
        draft: Any = None,
        session=None,
    ) -> dict[str, Any]:
        """Publish a template selection as one revision without changing the shared scenario."""
        from app.models import Tenant
        from app.services.ai.scenario_models import check_scenario_models_eligible

        if type(expected_version) is not int or expected_version <= 0:
            raise PlannerConflict("planner_not_editable")
        identity, task, stored, definition, plan, snapshot = await self._instruction_template_context(
            session, task_id, scenario_id, expected_version=expected_version
        )
        signature = instruction_template_signature(snapshot) if snapshot is not None else None
        if expected_template_signature != signature:
            raise PlannerConflict("instruction_template_changed")

        source = "scenario_template" if scenario_id is not None else "scenario_detach"
        if draft is not None and snapshot is not None:
            draft.max_tokens = snapshot.get("max_tokens")
            draft.media_overrides = dict(snapshot.get("media_overrides") or {})
            draft.summary_prompt = snapshot.get("summary_prompt")
            snapshot = methodology_snapshot_from_draft(
                draft, scenario_id=scenario_id, scenario_name=snapshot["name"], task_type=snapshot["task_type"]
            )
            source = "task_override"

        payer_id = await validate_plan_payer(session, plan, task.owner_user_id)
        if snapshot is not None:
            tenant_plan = await session.scalar(select(Tenant.plan).where(Tenant.id == task.tenant_id))
            eligible, reason = await check_scenario_models_eligible(
                session,
                model_ids=tuple(
                    snapshot.get(key) for key in ("text_llm_model_id", "image_llm_model_id", "video_llm_model_id")
                ),
                user_id=task.owner_user_id,
                tenant_plan=tenant_plan,
            )
            if not eligible:
                raise ExecutionPlanError(reason or "model_not_accessible_to_payer")

        previous_scenarios = (definition.get("methodology") or {}).get("scenarios") or {}
        retained_ids = {str(step.scenario_id) for step in plan.steps if step.scenario_id is not None}
        scenarios = {key: value for key, value in previous_scenarios.items() if key in retained_ids}
        if snapshot is not None:
            scenarios[str(scenario_id)] = snapshot
        if set(scenarios) != retained_ids:
            raise ExecutionPlanError("scenario_unavailable")

        new_definition = {
            "plan": plan.model_dump(mode="json"),
            "methodology": {"renderer_version": 1, "scenarios": scenarios},
            "payer_user_id": payer_id,
            "revision_meta": {
                "source": source,
                "is_task_override": source == "task_override",
                "actor_user_id": identity[1],
                "actor_username": str(getattr(get_current_user(), "username", "") or ""),
                "scenario_id": scenario_id,
            },
        }
        diff_tags = diff_revisions(definition, new_definition)
        new_definition["revision_meta"]["diff_tags"] = diff_tags
        new_revision = int(stored.revision) + 1
        async with session.begin_nested():
            session.add(
                TaskPlanRevision(
                    tenant_id=task.tenant_id,
                    task_id=task.id,
                    revision=new_revision,
                    scheduled_principal_id=stored.scheduled_principal_id,
                    definition_encrypted=encrypt_pii(_encode(new_definition)),
                )
            )
            await session.flush()
            session.add_all(
                TaskPlanBinding(
                    tenant_id=task.tenant_id,
                    task_id=task.id,
                    revision=new_revision,
                    name=binding.name,
                    **_binding_values(binding),
                )
                for binding in plan.bindings
            )
            await self._align_trigger_for_revision(
                session,
                task,
                old_revision=int(stored.revision),
                new_revision=new_revision,
                plan=plan,
                principal_id=stored.scheduled_principal_id,
            )
            task.version += 1
            await session.flush()
        return {
            "task_id": task.id,
            "revision": new_revision,
            "task_version": task.version,
            "scenario_id": scenario_id,
            "is_task_override": source == "task_override",
            "diff_tags": diff_tags,
        }

    @with_db_session
    async def save_task_methodology(
        self,
        task_id: int,
        *,
        draft: Any,
        save_mode: str = "task_override",
        expected_version: int | None = None,
        sync_task_ids: list[int] | None = None,
        session=None,
    ) -> dict[str, Any]:
        """Save inline methodology edits as a task-local revision or base scenario update."""
        from app.models import Tenant
        from app.services.ai.scenario_builder import ScenarioBuilder
        from app.services.ai.scenario_models import check_scenario_models_eligible
        from app.types import ScenarioTaskType

        if save_mode not in {"task_override", "update_scenario"}:
            raise ExecutionPlanError("invalid_save_mode")

        identity = await task_service._actor(session, ActionType.UPDATE)
        if not _permits(identity, "plannertask", ActionType.UPDATE):
            raise PermissionError("task_update_denied")
        if not _permits(identity, "agentscenario", ActionType.VIEW):
            raise PermissionError("scenario_view_denied")
        if save_mode == "update_scenario" and not _permits(identity, "agentscenario", ActionType.UPDATE):
            raise PermissionError("scenario_update_denied")

        task = await task_service._task(session, task_id, identity, lock=True)
        if task.owner_user_id != identity[1]:
            raise PermissionError("task_update_denied")
        if expected_version is not None:
            task_service._editable(task, expected_version)
        elif task.status in {"done", "cancelled"}:
            raise ExecutionPlanError("plan_revision_unavailable")

        stored = await self._revision(session, task)
        if stored is None:
            raise ExecutionPlanError("plan_revision_unavailable")

        raw_def = json.loads(decrypt_pii(stored.definition_encrypted))
        plan = parse_execution_plan(_encode(raw_def["plan"]))
        scenario_id = _primary_scenario_id_from_plan_dict(raw_def.get("plan"))
        if scenario_id is None:
            raise ExecutionPlanError("scenario_unavailable")

        old_scenarios = (raw_def.get("methodology") or {}).get("scenarios") or {}
        old_snap = old_scenarios.get(str(scenario_id)) or {}
        live_scenario = await session.scalar(
            select(AgentScenario)
            .where(AgentScenario.tenant_id == task.tenant_id, AgentScenario.id == scenario_id)
            .with_for_update()
        )
        if save_mode == "update_scenario" and (live_scenario is None or not bool(live_scenario.is_active)):
            raise ExecutionPlanError("scenario_unavailable")

        locked_tt = ScenarioTaskType.normalize(
            old_snap.get("task_type") or (live_scenario.task_type if live_scenario is not None else "social")
        )
        scenario_name = str(
            old_snap.get("name") or (live_scenario.name if live_scenario is not None else "") or draft.name or ""
        )
        payer_id = task.owner_user_id
        tenant_plan = await session.scalar(select(Tenant.plan).where(Tenant.id == task.tenant_id))

        eligible, reason_code = await check_scenario_models_eligible(
            session,
            model_ids=(draft.text_llm_model_id, draft.image_llm_model_id, draft.video_llm_model_id),
            user_id=payer_id,
            tenant_plan=tenant_plan,
        )
        if not eligible:
            raise ExecutionPlanError(reason_code or "model_not_accessible_to_payer")

        # Hidden settings belong to the chosen edit target, not the stale sidebar.
        if save_mode == "update_scenario":
            draft.max_tokens = live_scenario.max_tokens
            draft.media_overrides = dict(live_scenario.media_overrides or {})
            draft.summary_prompt = live_scenario.summary_prompt
        else:
            draft.max_tokens = old_snap.get("max_tokens")
            draft.media_overrides = dict(old_snap.get("media_overrides") or {})
            draft.summary_prompt = old_snap.get("summary_prompt")
        new_snapshot = methodology_snapshot_from_draft(
            draft,
            scenario_id=scenario_id,
            scenario_name=scenario_name,
            task_type=locked_tt,
        )
        diff_tags = diff_methodology_snapshots(old_snap, new_snapshot)

        if save_mode == "update_scenario" and live_scenario is not None:
            preserved_name = live_scenario.name
            preserved_desc = live_scenario.description
            preserved_active = live_scenario.is_active
            preserved_default = live_scenario.is_default
            preserved_max_tokens = live_scenario.max_tokens
            draft.task_type = locked_tt
            ScenarioBuilder.apply_draft(live_scenario, draft)
            live_scenario.name = preserved_name
            live_scenario.description = preserved_desc
            live_scenario.task_type = locked_tt
            live_scenario.is_active = preserved_active
            live_scenario.is_default = preserved_default
            live_scenario.max_tokens = preserved_max_tokens
            await session.flush()

        actor_user = get_current_user()
        actor_username = str(getattr(actor_user, "username", "") or "")
        is_override = save_mode == "task_override"
        source = "task_override" if is_override else "scenario_update"

        new_scenarios = dict(old_scenarios)
        new_scenarios[str(scenario_id)] = new_snapshot
        new_def: dict[str, Any] = {
            "plan": raw_def["plan"],
            "methodology": {"renderer_version": 1, "scenarios": new_scenarios},
            "revision_meta": {
                "source": source,
                "is_task_override": is_override,
                "actor_user_id": identity[1],
                "actor_username": actor_username,
                "scenario_id": scenario_id,
                "diff_tags": diff_tags,
            },
        }
        if raw_def.get("payer_user_id") is not None:
            new_def["payer_user_id"] = raw_def["payer_user_id"]

        new_revision = int(stored.revision) + 1
        encrypted = encrypt_pii(_encode(new_def))
        async with session.begin_nested():
            session.add(
                TaskPlanRevision(
                    tenant_id=task.tenant_id,
                    task_id=task.id,
                    revision=new_revision,
                    scheduled_principal_id=(stored.scheduled_principal_id if plan.trigger.type == "schedule" else None),
                    definition_encrypted=encrypted,
                )
            )
            await session.flush()
            session.add_all(
                TaskPlanBinding(
                    tenant_id=task.tenant_id,
                    task_id=task.id,
                    revision=new_revision,
                    name=binding.name,
                    **_binding_values(binding),
                )
                for binding in plan.bindings
            )
            await self._align_trigger_for_revision(
                session,
                task,
                old_revision=int(stored.revision),
                new_revision=new_revision,
                plan=plan,
                principal_id=stored.scheduled_principal_id,
            )
            task.version += 1
            await session.flush()

        other_sync: dict[str, Any] | None = None
        if save_mode == "update_scenario" and sync_task_ids:
            other_ids = [int(tid) for tid in sync_task_ids if isinstance(tid, int) and tid > 0 and tid != task.id]
            if other_ids:
                other_sync = await self.sync_scenario_to_tasks(
                    scenario_id,
                    task_ids=other_ids,
                    source="scenario_sync",
                    session=session,
                )

        return {
            "task_id": task.id,
            "revision": new_revision,
            "task_version": task.version,
            "scenario_id": scenario_id,
            "save_mode": save_mode,
            "is_task_override": is_override,
            "diff_tags": diff_tags,
            "other_sync": other_sync,
        }

    @with_db_session
    async def save_override_as_new_scenario(
        self,
        task_id: int,
        *,
        name: str | None = None,
        expected_version: int | None = None,
        session=None,
    ) -> dict[str, Any]:
        """Promote a task-local methodology snapshot into a new reusable AgentScenario."""
        from app.services.ai.scenario import next_copy_name, scenario_service
        from app.types import ScenarioTaskType, ThinkingEffort

        identity = await task_service._actor(session, ActionType.UPDATE)
        if not _permits(identity, "plannertask", ActionType.UPDATE):
            raise PermissionError("task_update_denied")
        if not _permits(identity, "agentscenario", ActionType.VIEW):
            raise PermissionError("scenario_view_denied")
        if not _permits(identity, "agentscenario", ActionType.CREATE):
            raise PermissionError("scenario_create_denied")

        task = await task_service._task(session, task_id, identity, lock=True)
        if task.owner_user_id != identity[1]:
            raise PermissionError("task_update_denied")
        if expected_version is not None:
            task_service._editable(task, expected_version)
        elif task.status in {"done", "cancelled"}:
            raise ExecutionPlanError("plan_revision_unavailable")

        stored = await self._revision(session, task)
        if stored is None:
            raise ExecutionPlanError("plan_revision_unavailable")

        raw_def = json.loads(decrypt_pii(stored.definition_encrypted))
        plan_dict = dict(raw_def["plan"])
        old_sid = _primary_scenario_id_from_plan_dict(plan_dict)
        if old_sid is None:
            raise ExecutionPlanError("scenario_unavailable")

        old_snap = ((raw_def.get("methodology") or {}).get("scenarios") or {}).get(str(old_sid))
        if not isinstance(old_snap, dict):
            raise ExecutionPlanError("scenario_unavailable")

        existing_names = list(
            (await session.scalars(select(AgentScenario.name).where(AgentScenario.tenant_id == task.tenant_id))).all()
        )
        clean_name = (name or "").strip()[:255]
        if not clean_name:
            base_name = str(old_snap.get("name") or f"Сценарий задачи #{task.id}")
            clean_name = next_copy_name(base_name, existing_names)

        promoted_type = ScenarioTaskType.normalize(old_snap.get("task_type"))
        if promoted_type == ScenarioTaskType.CRM.value:
            from app.integrations.catalog.crm_gate import creatable_for_current_actor

            if ScenarioTaskType.CRM.value not in await creatable_for_current_actor():
                raise ExecutionPlanError("crm_connector_required")

        new_scenario = await scenario_service.create_scenario(
            name=clean_name,
            description=None,
            task_type=promoted_type,
            thinking_effort=ThinkingEffort.normalize(
                old_snap.get("thinking_effort") or ThinkingEffort.from_llm_strategy(old_snap.get("llm_strategy"))
            ),
            analysis_types=list(old_snap.get("analysis_types") or []),
            content_types=list(old_snap.get("content_types") or []),
            scope=dict(old_snap.get("scope") or {}),
            base_prompt=old_snap.get("base_prompt"),
            media_overrides=dict(old_snap.get("media_overrides") or {}),
            summary_prompt=old_snap.get("summary_prompt"),
            max_tokens=old_snap.get("max_tokens"),
            output_schema=old_snap.get("output_schema"),
            is_active=True,
            is_default=False,
            llm_strategy=old_snap.get("llm_strategy"),
            text_llm_model_id=old_snap.get("text_llm_model_id"),
            image_llm_model_id=old_snap.get("image_llm_model_id"),
            video_llm_model_id=old_snap.get("video_llm_model_id"),
            tenant_id=task.tenant_id,
            session=session,
        )

        new_steps = []
        for step in plan_dict.get("steps") or []:
            if isinstance(step, dict) and step.get("scenario_id") == old_sid:
                updated_step = dict(step)
                updated_step["scenario_id"] = new_scenario.id
                new_steps.append(updated_step)
            else:
                new_steps.append(step)
        plan_dict["steps"] = new_steps
        if isinstance(plan_dict.get("social_plan"), dict) and plan_dict["social_plan"].get("scenario_id") == old_sid:
            sp = dict(plan_dict["social_plan"])
            sp["scenario_id"] = new_scenario.id
            plan_dict["social_plan"] = sp

        plan = parse_execution_plan(_encode(plan_dict))
        new_scenarios = dict((raw_def.get("methodology") or {}).get("scenarios") or {})
        if not any(isinstance(s, dict) and s.get("scenario_id") == old_sid for s in plan_dict.get("steps") or []):
            new_scenarios.pop(str(old_sid), None)
        new_scenarios[str(new_scenario.id)] = methodology_snapshot_from_scenario(new_scenario)

        actor_user = get_current_user()
        actor_username = str(getattr(actor_user, "username", "") or "")
        new_def: dict[str, Any] = {
            "plan": plan.model_dump(mode="json"),
            "methodology": {"renderer_version": 1, "scenarios": new_scenarios},
            "revision_meta": {
                "source": "plan_edit",
                "is_task_override": False,
                "actor_user_id": identity[1],
                "actor_username": actor_username,
                "scenario_id": new_scenario.id,
                "diff_tags": ["сценарий"],
            },
        }
        if raw_def.get("payer_user_id") is not None:
            new_def["payer_user_id"] = raw_def["payer_user_id"]

        new_revision = int(stored.revision) + 1
        encrypted = encrypt_pii(_encode(new_def))
        async with session.begin_nested():
            session.add(
                TaskPlanRevision(
                    tenant_id=task.tenant_id,
                    task_id=task.id,
                    revision=new_revision,
                    scheduled_principal_id=(stored.scheduled_principal_id if plan.trigger.type == "schedule" else None),
                    definition_encrypted=encrypted,
                )
            )
            await session.flush()
            session.add_all(
                TaskPlanBinding(
                    tenant_id=task.tenant_id,
                    task_id=task.id,
                    revision=new_revision,
                    name=binding.name,
                    **_binding_values(binding),
                )
                for binding in plan.bindings
            )
            await self._align_trigger_for_revision(
                session,
                task,
                old_revision=int(stored.revision),
                new_revision=new_revision,
                plan=plan,
                principal_id=stored.scheduled_principal_id,
            )
            task.version += 1
            await session.flush()

        return {
            "task_id": task.id,
            "revision": new_revision,
            "task_version": task.version,
            "scenario_id": new_scenario.id,
            "scenario_name": new_scenario.name,
        }

    @with_db_session
    async def list_revisions(
        self, task_id: int, *, limit: int = 20, include_comparison: bool = False, session=None
    ) -> list[dict[str, Any]]:
        """List recent TaskPlanRevisions with origin labels and concise diff tags."""
        identity = await task_service._actor(session, ActionType.VIEW)
        task = await task_service._task(session, task_id, identity)
        bounded_limit = max(1, min(50, int(limit)))
        rows = list(
            (
                await session.scalars(
                    select(TaskPlanRevision)
                    .where(TaskPlanRevision.tenant_id == task.tenant_id, TaskPlanRevision.task_id == task.id)
                    .order_by(TaskPlanRevision.revision.desc())
                    .limit(bounded_limit + 1)
                )
            ).all()
        )
        if not rows:
            return []

        may_view_sc = task.owner_user_id == identity[1] and _permits(identity, "agentscenario", ActionType.VIEW)
        decoded: list[tuple[TaskPlanRevision, dict[str, Any] | None]] = []
        for row in rows:
            try:
                decoded.append((row, json.loads(decrypt_pii(row.definition_encrypted))))
            except (PIIError, ValueError, TypeError):
                decoded.append((row, None))

        items: list[dict[str, Any]] = []
        for idx, (row, curr_def) in enumerate(decoded[:bounded_limit]):
            prev_def = decoded[idx + 1][1] if idx + 1 < len(decoded) else None
            meta = (curr_def.get("revision_meta") if isinstance(curr_def, dict) else None) or {}
            if not isinstance(meta, dict):
                meta = {}
            diff_tags = list(meta.get("diff_tags") or [])
            if not diff_tags and curr_def is not None:
                diff_tags = diff_revisions(prev_def, curr_def)

            scenario_name = ""
            thinking_effort = ""
            if may_view_sc and isinstance(curr_def, dict):
                sid = _primary_scenario_id_from_plan_dict(curr_def.get("plan"))
                if sid is not None:
                    snap = ((curr_def.get("methodology") or {}).get("scenarios") or {}).get(str(sid)) or {}
                    scenario_name = str(snap.get("name") or "")
                    thinking_effort = str(snap.get("thinking_effort") or "")
            else:
                diff_tags = [t for t in diff_tags if t not in {"промпт", "направления", "медиа", "модель", "глубина"}]

            created_at = getattr(row, "created_at", None)
            items.append(
                {
                    "revision": int(row.revision),
                    "created_at": created_at.isoformat() if created_at is not None else None,
                    "is_current": idx == 0,
                    "source": str(meta.get("source") or ""),
                    "origin_label": _revision_origin_label(meta, int(row.revision)),
                    "actor_username": str(meta.get("actor_username") or ""),
                    "is_task_override": bool(meta.get("is_task_override") or meta.get("source") == "task_override"),
                    "rolled_back_from": meta.get("rolled_back_from"),
                    "diff_tags": diff_tags,
                    "scenario_name": scenario_name,
                    "thinking_effort": thinking_effort,
                }
            )
            if include_comparison:
                items[-1]["comparison"] = (
                    revision_comparison(int(decoded[idx + 1][0].revision), prev_def, curr_def)
                    if may_view_sc and idx + 1 < len(decoded)
                    else None
                )
        return items

    @with_db_session
    async def get_task_scenario_drift(self, task_id: int, *, session=None) -> dict[str, Any] | None:
        """Inspect whether the task's latest revision drifted from its live AgentScenario."""
        identity = await task_service._actor(session, ActionType.VIEW)
        task = await task_service._task(session, task_id, identity)
        if not _permits(identity, "agentscenario", ActionType.VIEW):
            return None
        stored = await self._revision(session, task)
        if stored is None:
            return None
        try:
            raw_def = json.loads(decrypt_pii(stored.definition_encrypted))
        except (PIIError, ValueError, TypeError):
            return None
        sid = _primary_scenario_id_from_plan_dict(raw_def.get("plan"))
        if sid is None:
            return None
        live = await session.scalar(
            select(AgentScenario).where(AgentScenario.tenant_id == task.tenant_id, AgentScenario.id == sid)
        )
        return detect_scenario_drift(raw_def, {sid: live} if live is not None else {})

    @with_db_session
    async def rollback_revision(
        self,
        task_id: int,
        target_revision: int,
        *,
        expected_version: int | None = None,
        source: str = "rollback",
        session=None,
    ) -> dict[str, Any]:
        """Append a new TaskPlanRevision (vN+1) restoring target_revision (vK) without mutating history."""
        from app.models import Tenant
        from app.services.ai.scenario_models import check_scenario_models_eligible

        if type(target_revision) is not int or target_revision <= 0:
            raise ExecutionPlanError("invalid_plan_revision")

        identity = await task_service._actor(session, ActionType.UPDATE)
        if not _permits(identity, "plannertask", ActionType.UPDATE):
            raise PermissionError("task_update_denied")
        task = await task_service._task(session, task_id, identity, lock=True)
        if task.owner_user_id != identity[1]:
            raise PermissionError("task_update_denied")
        if expected_version is not None:
            task_service._editable(task, expected_version)
        elif task.status in {"done", "cancelled"}:
            raise ExecutionPlanError("plan_revision_unavailable")

        latest = await self._revision(session, task)
        target = await self._revision(session, task, target_revision)
        if latest is None or target is None or int(target.revision) == int(latest.revision):
            raise ExecutionPlanError("plan_revision_unavailable")

        latest_def = json.loads(decrypt_pii(latest.definition_encrypted))
        target_def = json.loads(decrypt_pii(target.definition_encrypted))
        target_plan = parse_execution_plan(_encode(target_def["plan"]))

        await _active_scenarios(session, identity, target_plan)
        await _validate_resources(session, identity, target_plan, task_id=task_id)

        payer_id = target_def.get("payer_user_id")
        if any(OPERATIONS[step.operation].llm for step in target_plan.steps) and not target_plan.dry_run:
            if target_plan.pay_with_own_account or payer_id is not None:
                payer_id = await validate_plan_payer(session, target_plan, task.owner_user_id)
            tenant_plan = await session.scalar(select(Tenant.plan).where(Tenant.id == task.tenant_id))
            scenarios_map = (target_def.get("methodology") or {}).get("scenarios") or {}
            model_ids: list[int | None] = []
            for snap in scenarios_map.values():
                if isinstance(snap, dict):
                    model_ids.extend(
                        [
                            snap.get("text_llm_model_id"),
                            snap.get("image_llm_model_id"),
                            snap.get("video_llm_model_id"),
                        ]
                    )
            eligible, reason_code = await check_scenario_models_eligible(
                session,
                model_ids=model_ids,
                user_id=payer_id or identity[1],
                tenant_plan=tenant_plan,
            )
            if not eligible:
                raise ExecutionPlanError(reason_code or "model_not_accessible_to_payer")

        target_meta = target_def.get("revision_meta") if isinstance(target_def.get("revision_meta"), dict) else {}
        actor_user = get_current_user()
        actor_username = str(getattr(actor_user, "username", "") or "")
        primary_sid = _primary_scenario_id_from_plan_dict(target_def.get("plan"))

        new_def: dict[str, Any] = {
            "plan": target_def["plan"],
            "methodology": target_def.get("methodology") or {"renderer_version": 1, "scenarios": {}},
            "revision_meta": {
                "source": source,
                "rolled_back_from": int(target.revision),
                "is_task_override": bool(
                    target_meta.get("is_task_override") or target_meta.get("source") == "task_override"
                ),
                "actor_user_id": identity[1],
                "actor_username": actor_username,
                "scenario_id": primary_sid,
                "diff_tags": diff_revisions(latest_def, target_def),
            },
        }
        if payer_id is not None:
            new_def["payer_user_id"] = payer_id

        new_revision = int(latest.revision) + 1
        principal_id = identity[1] if target_plan.trigger.type == "schedule" else None
        encrypted = encrypt_pii(_encode(new_def))
        async with session.begin_nested():
            session.add(
                TaskPlanRevision(
                    tenant_id=task.tenant_id,
                    task_id=task.id,
                    revision=new_revision,
                    scheduled_principal_id=principal_id,
                    definition_encrypted=encrypted,
                )
            )
            await session.flush()
            session.add_all(
                TaskPlanBinding(
                    tenant_id=task.tenant_id,
                    task_id=task.id,
                    revision=new_revision,
                    name=binding.name,
                    **_binding_values(binding),
                )
                for binding in target_plan.bindings
            )
            await self._align_trigger_for_revision(
                session,
                task,
                old_revision=int(latest.revision),
                new_revision=new_revision,
                plan=target_plan,
                principal_id=principal_id,
            )
            task.version += 1
            await session.flush()

        return {
            "task_id": task.id,
            "revision": new_revision,
            "rolled_back_from": int(target.revision),
            "task_version": task.version,
        }


execution_plan_service = ExecutionPlanService()
