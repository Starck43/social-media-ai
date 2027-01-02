"""Scenarios `/scenarios` — single-page scenario designer, flat task-type groups, duplicate & active usage."""

from __future__ import annotations

import copy
import logging
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select

from app.models.analysis.agent_scenario import AgentScenario
from app.services.ai.scenario_schema import ScenarioSchemaError, validate_scenario_values
from app.types import PromptVariable, ScenarioTaskType, ThinkingEffort

from .deps import add_flash, ensure_csrf, guard_web, perms_can, render

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/scenarios")

SENTIMENT_PRESETS: tuple[dict[str, str], ...] = (
    {"value": "negative", "label": "Негативный", "tone": "negative"},
    {"value": "neutral", "label": "Нейтральный", "tone": "neutral"},
    {"value": "positive", "label": "Позитивный", "tone": "positive"},
    {"value": "mixed", "label": "Смешанный", "tone": "mixed"},
)

TOXICITY_LEVELS: tuple[dict[str, Any], ...] = (
    {
        "value": "low",
        "threshold": 0.35,
        "label": "Чувствительный",
        "hint": "Ловит мягкий негатив, колкости и сарказм",
        "tone": "low",
    },
    {
        "value": "medium",
        "threshold": 0.65,
        "label": "Сбалансированный",
        "hint": "Фиксирует явную грубость и оскорбления",
        "tone": "medium",
    },
    {
        "value": "high",
        "threshold": 0.85,
        "label": "Только критичная",
        "hint": "Реагирует на прямую агрессию и спам",
        "tone": "high",
    },
)

INTENT_PRESETS: tuple[dict[str, str], ...] = (
    {"value": "purchase", "label": "Покупка"},
    {"value": "question", "label": "Вопрос"},
    {"value": "complaint", "label": "Жалоба"},
    {"value": "feedback", "label": "Отзыв"},
    {"value": "recommendation", "label": "Рекомендация"},
)

_TOXICITY_THRESHOLD_BY_LEVEL: dict[str, float] = {item["value"]: float(item["threshold"]) for item in TOXICITY_LEVELS}


def _parse_csv_items(raw: str | None, *, limit: int = 20) -> list[str]:
    """Split comma/semicolon/newline-separated custom user labels into a clean unique list."""
    import re

    if not raw:
        return []
    seen: set[str] = set()
    items: list[str] = []
    for part in re.split(r"[,;\n]+", str(raw)):
        cleaned = " ".join(part.strip().split())[:80]
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        items.append(cleaned)
        if len(items) >= limit:
            break
    return items


def _clamp_int(raw: Any, default: int, *, low: int, high: int) -> int:
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(high, val))


_CRM_SCOPE_KEYS = ("crm", "crm_mode", "greetings", "digest", "pii")


def _extract_crm_scope(raw_scope: dict[str, Any] | None) -> dict[str, Any]:
    """Keep neutral CRM template scope blocks without storing connection pins or plaintext PII flags."""
    if not isinstance(raw_scope, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _CRM_SCOPE_KEYS:
        val = raw_scope.get(key)
        if val is None:
            continue
        cloned = copy.deepcopy(val)
        if key == "crm" and isinstance(cloned, dict):
            cloned.pop("connection", None)
        if key == "pii" and isinstance(cloned, dict):
            cloned["plaintext_in_artifacts"] = False
        out[key] = cloned
    return out


def _extract_visual_scope(scope: dict[str, Any] | None) -> dict[str, Any]:
    """Project `AgentScenario.scope` into visual UI controls (no raw JSON exposed)."""
    from app.core.analysis_constants import BUSINESS_TOPIC_PRESETS

    data = scope if isinstance(scope, dict) else {}

    sent_cfg = data.get("sentiment") if isinstance(data.get("sentiment"), dict) else {}
    raw_sent = [str(v) for v in (sent_cfg.get("categories") or []) if v]
    valid_sent = {item["value"] for item in SENTIMENT_PRESETS}
    sentiment_categories = [v for v in raw_sent if v in valid_sent] or ["negative", "neutral", "positive"]

    topics_cfg = data.get("topics") if isinstance(data.get("topics"), dict) else {}
    preset_set = set(BUSINESS_TOPIC_PRESETS)
    topic_presets = [str(v) for v in (topics_cfg.get("preset_topics") or []) if str(v) in preset_set]
    custom_topics_list = [str(v) for v in (topics_cfg.get("custom_topics") or []) if v]
    max_topics = _clamp_int(topics_cfg.get("max_topics"), 5, low=1, high=15)

    kw_cfg = data.get("keywords") if isinstance(data.get("keywords"), dict) else {}
    max_keywords = _clamp_int(kw_cfg.get("max_keywords"), 15, low=3, high=40)
    custom_keywords_list = [str(v) for v in (kw_cfg.get("custom_keywords") or []) if v]

    tox_cfg = data.get("toxicity") if isinstance(data.get("toxicity"), dict) else {}
    tox_level = str(tox_cfg.get("level") or "").strip().lower()
    if tox_level not in _TOXICITY_THRESHOLD_BY_LEVEL:
        try:
            thr = float(tox_cfg.get("threshold", 0.65))
        except (TypeError, ValueError):
            thr = 0.65
        tox_level = "low" if thr <= 0.45 else ("medium" if thr <= 0.75 else "high")

    intent_cfg = data.get("intent") if isinstance(data.get("intent"), dict) else {}
    valid_intents = {item["value"] for item in INTENT_PRESETS}
    raw_intents = [str(v) for v in (intent_cfg.get("intent_types") or intent_cfg.get("categories") or []) if v]
    intent_categories = [v for v in raw_intents if v in valid_intents] or [
        "purchase",
        "question",
        "complaint",
        "feedback",
    ]
    custom_intents_list = [str(v) for v in (intent_cfg.get("custom_intents") or []) if v]

    event_based = bool(data.get("event_based", False))
    relevance_filter = bool(data.get("relevance_filter", False))
    try:
        conf_pct = round(float(data.get("min_confidence", 0.7)) * 100)
    except (TypeError, ValueError):
        conf_pct = 70
    min_confidence_pct = max(50, min(90, int(round(conf_pct / 5) * 5)))

    comp_cfg = data.get("competitor") if isinstance(data.get("competitor"), dict) else {}
    remembered_brands = [str(b) for b in (comp_cfg.get("brand_names") or comp_cfg.get("competitor_list") or []) if b]

    return {
        "sentiment_categories": sentiment_categories,
        "topic_presets": topic_presets,
        "custom_topics": ", ".join(custom_topics_list),
        "max_topics": max_topics,
        "max_keywords": max_keywords,
        "custom_keywords": ", ".join(custom_keywords_list),
        "toxicity_level": tox_level,
        "intent_categories": intent_categories,
        "custom_intents": ", ".join(custom_intents_list),
        "event_based": event_based,
        "relevance_filter": relevance_filter,
        "min_confidence_pct": min_confidence_pct,
        "remembered_brands": ", ".join(remembered_brands),
    }


async def _scenario_usage_map(
    request: Request, *, only_scenario_id: int | None = None
) -> dict[int, list[dict[str, Any]]]:
    """Return active (non-closed) tasks linked to scenarios in this workspace."""
    from app.core.tenant_context import current_tenant_id, is_bypass

    tenant_id = getattr(request.state, "tenant_id", None)
    if tenant_id is None or is_bypass() or tenant_id != current_tenant_id():
        return {}

    can_planner = perms_can(request, "plannertask", "view")
    can_legacy = perms_can(request, "agenttask", "view")
    if not (can_planner or can_legacy):
        return {}

    by_scenario: dict[int, list[dict[str, Any]]] = {}
    seen_titles: dict[int, set[str]] = {}

    if can_planner:
        import json

        from app.core.database import async_session_maker
        from app.core.pii import PIIError, decrypt_pii
        from app.models import TaskPlanRevision
        from app.models.planner import Task
        from app.services.execution_plan_contracts import ExecutionPlanError
        from app.services.planner.canonical_tasks import task_service
        from app.services.task_chat import _latest_definition
        from app.services.workspace.task_hub import OPEN_STATUSES, STATUS_LABELS
        from app.types import ActionType

        try:
            async with async_session_maker() as session:
                identity = await task_service.action_actor(session, ActionType.VIEW)
                tasks = list(
                    (
                        await session.scalars(
                            select(Task)
                            .where(
                                Task.tenant_id == identity[0],
                                task_service.visibility(identity[1], identity[2]),
                                Task.status.in_(OPEN_STATUSES),
                                Task.deleted_at.is_(None),
                            )
                            .order_by(Task.id)
                        )
                    ).all()
                )
                if tasks:
                    task_ids = tuple(t.id for t in tasks)
                    revisions = list(
                        (
                            await session.scalars(
                                select(TaskPlanRevision)
                                .where(
                                    TaskPlanRevision.tenant_id == identity[0],
                                    TaskPlanRevision.task_id.in_(task_ids),
                                )
                                .order_by(TaskPlanRevision.task_id, TaskPlanRevision.revision.desc())
                            )
                        ).all()
                    )
                    latest_rev: dict[int, TaskPlanRevision] = {}
                    for rev in revisions:
                        if rev.task_id not in latest_rev:
                            latest_rev[rev.task_id] = rev

                    for t in tasks:
                        stored = latest_rev.get(t.id)
                        if stored is None:
                            continue
                        try:
                            raw_def = json.loads(decrypt_pii(stored.definition_encrypted))
                            plan, _ = _latest_definition(stored)
                        except (ExecutionPlanError, PIIError, ValueError, KeyError, TypeError):
                            continue
                        linked_ids = {int(step.scenario_id) for step in plan.steps if step.scenario_id is not None}
                        if only_scenario_id is not None:
                            if only_scenario_id not in linked_ids:
                                continue
                            linked_ids = {only_scenario_id}
                        meta = raw_def.get("revision_meta") if isinstance(raw_def.get("revision_meta"), dict) else {}
                        is_task_override = bool(meta.get("is_task_override") or meta.get("source") == "task_override")
                        can_edit_task = perms_can(request, "plannertask", "update") and await task_service._can_edit(
                            session, t, identity
                        )
                        title = (task_service.project(t).title or "").strip() or f"Задача #{t.id}"
                        for sid in linked_ids:
                            bucket = by_scenario.setdefault(sid, [])
                            bucket.append(
                                {
                                    "id": t.id,
                                    "name": title,
                                    "status_label": STATUS_LABELS.get(t.status, t.status),
                                    "href": f"/web/tasks/{t.id}",
                                    "is_canonical": True,
                                    "can_edit": can_edit_task,
                                    "is_task_override": is_task_override,
                                    "revision": int(stored.revision),
                                }
                            )
                            seen_titles.setdefault(sid, set()).add(title.casefold())
        except Exception:  # noqa: BLE001 — usage block degrades to empty if task query fails
            logger.warning("Could not query canonical task usage for scenarios", exc_info=True)

    if can_legacy:
        from app.services.ai.scenario import active_scenario_schedules

        for legacy in await active_scenario_schedules(tenant_id, only_scenario_id):
            sid = getattr(legacy, "agent_scenario_id", None)
            if not sid:
                continue
            key_name = (legacy.name or "").strip().casefold()
            if key_name in seen_titles.get(sid, set()):
                continue
            by_scenario.setdefault(sid, []).append(
                {
                    "id": legacy.id,
                    "name": legacy.name,
                    "status_label": "Активна",
                    "href": "/web/tasks",
                }
            )
            seen_titles.setdefault(sid, set()).add(key_name)

    for items in by_scenario.values():
        items.sort(key=lambda item: ((item.get("name") or "").casefold(), int(item.get("id") or 0)))

    return by_scenario


@router.get("")
@router.get("/")
async def scenarios_list(request: Request):
    """List workspace scenarios and global base templates grouped flatly by task type."""
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.services.ai.scenario_capabilities import task_type_focus_catalog
    from app.services.ai.scenario_templates import load_templates
    from app.types import AnalysisType

    tenant_id = request.state.tenant_id
    perms = getattr(request.state, "web_perms", None)
    can_view_tasks = perms_can(request, "plannertask", "view") or perms_can(request, "agenttask", "view")
    can_create_task = perms_can(request, "plannertask", "create")
    can_create = perms_can(request, "agentscenario", "create")
    can_update = perms_can(request, "agentscenario", "update")
    can_delete = perms_can(request, "agentscenario", "delete")
    is_superuser = bool(perms and getattr(perms, "is_superuser_role", False))

    rows = await AgentScenario.objects.filter(tenant_id=tenant_id).order_by(AgentScenario.name, AgentScenario.id)
    templates = await load_templates()
    usage_map = await _scenario_usage_map(request) if can_view_tasks else {}
    analysis_labels = {item.db_value: item.display_name for item in AnalysisType}
    focus_catalog = task_type_focus_catalog()

    def _var_labels(keys: list[str]) -> list[str]:
        labels: list[str] = []
        for k in keys:
            member = PromptVariable.get_by_value(k)
            if member is not None:
                labels.append(member.label)
        return labels

    def _focus_labels(tt: str, scope: dict[str, Any] | None) -> list[str]:
        if tt == "social" or not isinstance(scope, dict):
            return []
        raw = scope.get("focus_options") or []
        by_key = {item["value"]: item["label"] for item in focus_catalog.get(tt, [])}
        return [by_key[k] for k in raw if k in by_key]

    def _excerpt(text: str | None) -> str:
        clean = " ".join((text or "").split())
        return clean if len(clean) <= 180 else clean[:177] + "…"

    grouped_items: dict[str, list[dict[str, Any]]] = {tt.value: [] for tt in ScenarioTaskType.ordered()}
    for r in rows:
        task_type = ScenarioTaskType.normalize(getattr(r, "task_type", None))
        effort = ThinkingEffort.normalize(
            getattr(r, "thinking_effort", None) or ThinkingEffort.from_llm_strategy(getattr(r, "llm_strategy", None))
        )
        media = set(ScenarioBuilder.media_types_for(list(r.content_types or [])))
        include_media = bool(media - {"text"}) if media else False
        active_tasks = usage_map.get(r.id, [])
        draft = ScenarioBuilder.draft_from_scenario(r)
        grouped_items[task_type].append(
            {
                "id": r.id,
                "slug": None,
                "is_template": False,
                "name": r.name,
                "description": r.description or "",
                "task_type": task_type,
                "task_type_label": ScenarioTaskType(task_type).label,
                "thinking_effort": effort,
                "thinking_effort_label": ThinkingEffort(effort).label,
                "is_active": r.is_active,
                "include_media": include_media,
                "media_label": "Текст и медиа" if include_media else "Только текст",
                "analysis_types": (
                    [analysis_labels.get(value, value) for value in (r.analysis_types or [])]
                    if task_type == "social"
                    else _focus_labels(task_type, r.scope)
                ),
                "prompt_variable_labels": _var_labels(draft.prompt_variables),
                "prompt_excerpt": _excerpt(r.base_prompt),
                "task_count": len(active_tasks) if can_view_tasks else None,
            }
        )

    allowed_template_types = set(await _creatable_task_types(request))
    templates = [tpl for tpl in templates if ScenarioTaskType.normalize(tpl.get("task_type")) in allowed_template_types]
    for tpl in templates:
        tt = ScenarioTaskType.normalize(tpl.get("task_type"))
        eff = ThinkingEffort.normalize(tpl.get("thinking_effort"))
        inc_media = bool(tpl.get("include_media", True))
        grouped_items[tt].append(
            {
                "id": None,
                "slug": tpl["slug"],
                "is_template": True,
                "name": tpl["name"],
                "description": tpl.get("description") or "",
                "task_type": tt,
                "task_type_label": ScenarioTaskType(tt).label,
                "thinking_effort": eff,
                "thinking_effort_label": ThinkingEffort(eff).label,
                "is_active": True,
                "include_media": inc_media,
                "media_label": "Текст и медиа" if inc_media else "Только текст",
                "analysis_types": (
                    [analysis_labels.get(value, value) for value in (tpl.get("analysis_types") or [])]
                    if tt == "social"
                    else _focus_labels(tt, tpl.get("scope"))
                ),
                "prompt_variable_labels": _var_labels(tpl.get("prompt_variables") or []),
                "prompt_excerpt": _excerpt(tpl.get("base_prompt")),
                "task_count": None,
            }
        )

    scenario_groups = [
        {
            "key": tt.value,
            "label": tt.label,
            "description": tt.description,
            "count": len(grouped_items[tt.value]),
            "my_count": sum(1 for item in grouped_items[tt.value] if not item["is_template"]),
            "template_count": sum(1 for item in grouped_items[tt.value] if item["is_template"]),
            "scenarios": grouped_items[tt.value],
        }
        for tt in ScenarioTaskType.ordered()
        if grouped_items[tt.value]
    ]
    from app.services.ai.nl_scenario_builder import (
        ACTION_OPTIONS,
        CONNECTOR_META,
        EXPORT_FORMAT_OPTIONS,
        TRIGGER_OPTIONS,
        WORKSPACE_SKILLS,
        build_scenarios_dock_context,
        list_role_templates_with_status,
    )

    service_ctx: dict = {}
    connected_keys: set[str] = set()
    try:
        from app.web.section_services import section_service_context

        fetched_ctx = await section_service_context(request, "scenarios")
        if not (rows or templates):
            service_ctx = fetched_ctx
        states = fetched_ctx.get("connector_states") or {}
        if isinstance(states, dict):
            for plat, st in states.items():
                tone = getattr(st, "tone", None) if not isinstance(st, dict) else st.get("tone")
                if tone == "ok":
                    connected_keys.add(str(plat))
    except Exception:
        pass

    role_templates = list_role_templates_with_status(connected_keys)
    missing_connectors = len({k for k in CONNECTOR_META if k not in connected_keys})
    scenarios_dock = build_scenarios_dock_context(
        template_count=len(role_templates),
        missing_connectors=missing_connectors,
    )

    return render(
        request,
        "web/scenarios.html",
        section="scenarios",
        **service_ctx,
        scenario_groups=scenario_groups,
        has_scenarios=bool(rows or templates),
        my_count=len(rows),
        templates_count=len(templates),
        total_count=len(rows) + len(templates),
        can_create=can_create,
        can_update=can_update,
        can_delete=can_delete,
        can_create_task=can_create_task,
        can_view_tasks=can_view_tasks,
        is_superuser=is_superuser,
        role_templates=role_templates,
        workspace_skills=WORKSPACE_SKILLS,
        nl_connector_meta=CONNECTOR_META,
        nl_connected_keys=sorted(connected_keys),
        nl_trigger_options=TRIGGER_OPTIONS,
        nl_action_options=ACTION_OPTIONS,
        nl_export_options=EXPORT_FORMAT_OPTIONS,
        scenarios_dock=scenarios_dock,
    )


# ── editor helpers ──────────────────────────────────────────────────────────


def _json_object(raw: str, label: str) -> dict:
    """Parse a JSON object field, with the field name in the error message."""
    import json

    raw = raw.strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label}: некорректный JSON ({exc.msg}, строка {exc.lineno})")
    if not isinstance(parsed, dict):
        raise ValueError(f'{label}: нужен JSON-объект, например {{"keywords": ["встреча"]}}')
    return parsed


def _pretty_json(value: object) -> str:
    """Pretty-print a JSON column for a textarea: `null` becomes `{}`."""
    import json

    return json.dumps(value or {}, ensure_ascii=False, indent=2)


async def _own_scenario(request: Request, scenario_id: int) -> "AgentScenario | None":
    """Fetch one scenario of the current workspace, or None (fail-closed)."""
    from app.models import AgentScenario

    return await AgentScenario.objects.get(id=scenario_id, tenant_id=request.state.tenant_id)


def _enum_by_value(enum_cls, raw: str):
    """Resolve a form value to its enum member, or None when unknown/blank."""
    if not raw:
        return None
    getter = getattr(enum_cls, "get_by_value", None)
    member = getter(raw) if getter is not None else None
    if member is None:
        member = next((m for m in enum_cls if m.value == raw), None)
    if member is None:
        member = enum_cls[raw] if raw in enum_cls.__members__ else None
    return member


def _request_memory_actor(request: Request) -> tuple[int, bool] | None:
    """Return the active workspace member allowed to see personal preferences."""
    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    if user is None or not isinstance(getattr(user, "id", None), int) or tenant_id is None:
        return None
    for membership in getattr(request.state, "memberships", []) or []:
        if (
            membership.tenant_id == tenant_id
            and membership.user_id == user.id
            and membership.channel == "web"
            and membership.is_active
        ):
            return user.id, bool(membership.is_owner)
    return None


def _tenant_plan(request: Request) -> str | None:
    tenant = getattr(request.state, "tenant", None)
    return getattr(tenant, "plan", None) if tenant is not None else None


async def _load_models_for_request(request: Request, *, wired_model_id: int | None = None) -> list[dict[str, Any]]:
    from app.services.ai.scenario_models import load_workspace_scenario_models

    actor = _request_memory_actor(request)
    user = getattr(request.state, "web_user", None)
    user_id = actor[0] if actor else (getattr(user, "id", None) if user else None)
    return await load_workspace_scenario_models(
        user_id=user_id,
        tenant_plan=_tenant_plan(request),
        wired_model_id=wired_model_id,
    )


# ── single-page designer ─────────────────────────────────────────────────────



async def _connected_connector_keys(request: Request) -> set[str]:
    connected: set[str] = set()
    try:
        from app.web.section_services import section_service_context

        ctx = await section_service_context(request, "scenarios")
        states = ctx.get("connector_states") or {}
        if isinstance(states, dict):
            for plat, st in states.items():
                tone = getattr(st, "tone", None) if not isinstance(st, dict) else st.get("tone")
                if tone == "ok":
                    connected.add(str(plat))
    except Exception:
        pass
    return connected


@router.post("/nl-draft")
async def scenario_nl_draft(request: Request):
    """Parse a Russian NL description or role template into a 5-step preview without writing DB."""
    from fastapi.responses import JSONResponse

    from app.services.ai.nl_scenario_builder import parse_nl_scenario_draft

    headers = {"Cache-Control": "private, no-store"}
    if not (perms_can(request, "agentscenario", "create") or perms_can(request, "agentscenario", "view")):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403, headers=headers)

    form = await request.form()
    if not ensure_csrf(request, str(form.get("_csrf") or "")):
        return JSONResponse({"ok": False, "error": "invalid_csrf"}, status_code=403, headers=headers)

    prompt = str(form.get("prompt") or "")
    template_slug = str(form.get("template_slug") or "")
    connected_keys = await _connected_connector_keys(request)

    try:
        draft = parse_nl_scenario_draft(
            prompt=prompt,
            template_slug=template_slug,
            connected_keys=connected_keys,
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": "validation_error", "message": str(exc)}, status_code=422, headers=headers)

    return JSONResponse({"ok": True, "draft": draft}, headers=headers)


@router.post("/nl-save")
async def scenario_nl_save(request: Request):
    """Validate and save an edited 5-step NL scenario into canonical AgentScenario storage."""
    from fastapi.responses import JSONResponse

    from app.services.ai.nl_scenario_builder import build_canonical_scenario_payload
    from app.services.ai.scenario import PlanLimitError, scenario_service

    headers = {"Cache-Control": "private, no-store"}
    is_ajax = "application/json" in (request.headers.get("accept") or "").lower() or (
        request.headers.get("x-requested-with") == "XMLHttpRequest"
    )
    form = await request.form()
    if not ensure_csrf(request, str(form.get("_csrf") or "")):
        if is_ajax:
            return JSONResponse({"ok": False, "error": "invalid_csrf"}, status_code=403, headers=headers)
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse("/web/scenarios", status_code=303)

    if not perms_can(request, "agentscenario", "create"):
        if is_ajax:
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403, headers=headers)
        return guard_web(request, "agentscenario", "create", back="/web/scenarios")

    sources = [str(v) for v in form.getlist("sources") if str(v).strip()]
    skills = [str(v) for v in form.getlist("skills") if str(v).strip()]
    raw_hitl = str(form.get("require_hitl") or "").strip().lower()
    require_hitl = raw_hitl in {"1", "true", "on", "yes"}

    try:
        payload = build_canonical_scenario_payload(
            name=str(form.get("name") or ""),
            description=str(form.get("description") or ""),
            task_type=str(form.get("task_type") or "general"),
            trigger=str(form.get("trigger") or "daily_0900"),
            sources=sources,
            skills=skills,
            instruction=str(form.get("instruction") or ""),
            action=str(form.get("action") or "today_brief"),
            export_format=str(form.get("export_format") or "none"),
            require_hitl=require_hitl,
            template_slug=str(form.get("template_slug") or ""),
        )
    except ValueError as exc:
        if is_ajax:
            return JSONResponse({"ok": False, "error": "validation_error", "message": str(exc)}, status_code=422, headers=headers)
        add_flash(request, "error", str(exc))
        return RedirectResponse("/web/scenarios", status_code=303)

    try:
        scenario = await scenario_service.create_scenario(
            name=payload["name"],
            description=payload["description"],
            task_type=payload["task_type"],
            thinking_effort=payload["thinking_effort"],
            tenant_id=request.state.tenant_id,
            analysis_types=payload["analysis_types"],
            content_types=payload["content_types"],
            scope=payload["scope"],
            base_prompt=payload["base_prompt"],
            media_overrides={},
            summary_prompt=None,
            is_active=payload["is_active"],
            is_default=False,
            max_tokens=None,
            llm_strategy=None,
            text_llm_model_id=None,
            image_llm_model_id=None,
            video_llm_model_id=None,
        )
    except (PlanLimitError, ScenarioSchemaError) as exc:
        if is_ajax:
            return JSONResponse({"ok": False, "error": "save_failed", "message": str(exc)}, status_code=409, headers=headers)
        add_flash(request, "error", str(exc))
        return RedirectResponse("/web/scenarios", status_code=303)

    redirect_url = f"/web/scenarios/{scenario.id}"
    if is_ajax:
        return JSONResponse(
            {"ok": True, "scenario_id": scenario.id, "redirect_url": redirect_url},
            status_code=201,
            headers=headers,
        )
    add_flash(request, "success", f"Сценарий «{scenario.name}» сохранён (HITL защищён)")
    return RedirectResponse(redirect_url, status_code=303)


@router.get("/new")
async def scenario_new(request: Request):
    """Start the progressive creation wizard (optional ?template=<slug> or ?duplicate_from=<id> prefill)."""
    denied = guard_web(request, "agentscenario", "create", back="/scenarios")
    if denied is not None:
        return denied

    from app.services.ai import scenario_prefs
    from app.services.ai.scenario import next_copy_name
    from app.services.ai.scenario_builder import ScenarioBuilder, ScenarioDraft
    from app.services.ai.scenario_templates import expand_template_async

    duplicate_raw = (request.query_params.get("duplicate_from") or "").strip()
    template_slug = (request.query_params.get("template") or "").strip().lower()
    actor = _request_memory_actor(request)
    initial_template_slug: str | None = None
    duplicate_from_name: str | None = None
    draft: ScenarioDraft | None = None

    if duplicate_raw.isdigit():
        source = await _own_scenario(request, int(duplicate_raw))
        if source is not None:
            existing_rows = await AgentScenario.objects.filter(tenant_id=request.state.tenant_id)
            draft = ScenarioBuilder.draft_from_scenario(source)
            draft.name = next_copy_name(source.name, (row.name for row in existing_rows))
            draft.is_active = True
            draft.is_default = False
            duplicate_from_name = source.name
        else:
            add_flash(request, "warning", "Исходный сценарий для дублирования не найден — открыт пустой черновик")
    elif template_slug:
        try:
            draft = await expand_template_async(template_slug)
            initial_template_slug = template_slug
        except ValueError:
            add_flash(request, "warning", f"Шаблон «{template_slug}» не найден — открыт пустой черновик")

    if draft is None:
        draft = await scenario_prefs.apply_to_draft(
            ScenarioDraft(
                name="",
                task_type=ScenarioTaskType.SOCIAL.value,
                thinking_effort=ThinkingEffort.MEDIUM.value,
                is_active=True,
                content_types=ScenarioBuilder.content_types_for_media(True),
                scope={"prompt_variables": PromptVariable.default_for_task_type(ScenarioTaskType.SOCIAL.value)},
            ),
            actor_user_id=actor[0] if actor else None,
            is_owner=actor[1] if actor else False,
        )
    return await _editor_page(
        request,
        draft=draft,
        create=True,
        initial_template_slug=initial_template_slug,
        duplicate_from_name=duplicate_from_name,
    )


@router.get("/{scenario_id}")
async def scenario_detail(request: Request, scenario_id: int):
    """Read + edit one saved scenario."""
    scenario = await _own_scenario(request, scenario_id)
    if scenario is None:
        add_flash(request, "error", "Сценарий не найден")
        return RedirectResponse("/scenarios", status_code=302)

    from app.services.ai.scenario_builder import ScenarioBuilder

    draft = ScenarioBuilder.draft_from_scenario(scenario)
    return await _editor_page(
        request,
        draft=draft,
        create=False,
        scenario_id=scenario.id,
        scenario_meta={
            "updated_at": getattr(scenario, "updated_at", None),
            "created_at": getattr(scenario, "created_at", None),
        },
    )


@router.post("/{scenario_id}/duplicate")
async def scenario_duplicate(
    request: Request,
    scenario_id: int,
    token: str = Form("", alias="_csrf"),
):
    """Redirect to an unsaved duplicate draft without creating a DB row until the user saves."""
    back = f"/scenarios/{scenario_id}"
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(back, status_code=302)

    denied = guard_web(request, "agentscenario", "create", back=back)
    if denied is not None:
        return denied

    source = await _own_scenario(request, scenario_id)
    if source is None:
        add_flash(request, "error", "Сценарий не найден")
        return RedirectResponse("/scenarios", status_code=302)

    return RedirectResponse(f"/scenarios/new?duplicate_from={source.id}", status_code=302)


@router.post("/{scenario_id}/toggle-active")
async def scenario_toggle_active(
    request: Request,
    scenario_id: int,
    token: str = Form("", alias="_csrf"),
):
    """Toggle `is_active` for one workspace scenario directly from the list actions menu."""
    from app.services.ai.scenario import scenario_service

    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse("/scenarios", status_code=302)

    denied = guard_web(request, "agentscenario", "update", back="/scenarios")
    if denied is not None:
        return denied

    scenario = await _own_scenario(request, scenario_id)
    if scenario is None:
        add_flash(request, "error", "Сценарий не найден")
        return RedirectResponse("/scenarios", status_code=302)

    next_state = not bool(scenario.is_active)
    await scenario_service.toggle_scenario_status(scenario.id, next_state)
    state_word = "активирован" if next_state else "деактивирован"
    add_flash(request, "success", f"Сценарий «{scenario.name}» {state_word}")
    return RedirectResponse("/scenarios", status_code=302)


@router.post("/{scenario_id}/delete")
async def scenario_delete(
    request: Request,
    scenario_id: int,
    token: str = Form("", alias="_csrf"),
):
    """Safely delete a scenario, pausing and detaching linked active tasks while preserving history."""
    from app.services.ai.scenario import scenario_service

    back = f"/scenarios/{scenario_id}"
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(back, status_code=302)

    denied = guard_web(request, "agentscenario", "delete", back=back)
    if denied is not None:
        return denied

    tenant_id = getattr(request.state, "tenant_id", None)
    result = None
    if tenant_id is not None:
        user = getattr(request.state, "web_user", None)
        result = await scenario_service.delete_scenario_safely(
            scenario_id, tenant_id=tenant_id, actor_user_id=getattr(user, "id", None)
        )
    if result is None or result.get("not_found"):
        add_flash(request, "error", "Сценарий не найден")
        return RedirectResponse("/scenarios", status_code=302)
    if not result.get("deleted"):
        add_flash(request, "error", "Не удалось удалить сценарий")
        return RedirectResponse("/scenarios", status_code=302)

    total_paused = int(result.get("total_paused") or 0)
    if total_paused > 0:
        add_flash(
            request,
            "success",
            f"Сценарий «{result['name']}» удалён. Приостановлено связанных задач: {total_paused} — задачи и старые результаты сохранены.",
        )
    else:
        add_flash(request, "success", f"Сценарий «{result['name']}» удалён")
    return RedirectResponse("/scenarios", status_code=302)


@router.get("/{scenario_id}/preview")
async def scenario_preview(request: Request, scenario_id: int):
    """The final-prompt preview for an existing scenario."""
    scenario = await _own_scenario(request, scenario_id)
    if scenario is None:
        add_flash(request, "error", "Сценарий не найден")
        return RedirectResponse("/scenarios", status_code=302)

    from app.services.ai.scenario_builder import ScenarioBuilder

    draft = ScenarioBuilder.draft_from_scenario(scenario)
    blocks = ScenarioBuilder.preview_blocks(draft)
    return render(
        request,
        "web/scenario_preview.html",
        section="scenarios",
        scenario=scenario,
        blocks=blocks,
        base_media=blocks["base_media"],
    )


@router.post("/preview")
async def scenario_preview_build(request: Request):
    """Live final-prompt preview from the current (unsaved) editor form."""
    from app.services.ai.scenario_builder import ScenarioBuilder

    try:
        draft, _note = _draft_from_form(await request.form(), allowed_task_types=await _creatable_task_types(request))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    blocks = ScenarioBuilder.preview_blocks(draft)
    return render(
        request,
        "web/scenario_preview.html",
        section="scenarios",
        scenario=None,
        blocks=blocks,
        base_media=blocks["base_media"],
        csrf="",
        flashes=[],
        user=getattr(request.state, "web_user", None),
        memberships=getattr(request.state, "memberships", []) or [],
        workspaces=getattr(request.state, "workspaces", []) or [],
        tenant=getattr(request.state, "tenant", None),
        perms=getattr(request.state, "web_perms", None),
    )


async def _creatable_task_types(request: Request) -> tuple[str, ...]:
    """Task types the acting user may create: `crm` needs a verified CRM connection of the actor."""
    from app.integrations.catalog.crm_gate import connected_provider_ids, creatable_task_types

    user = getattr(request.state, "web_user", None)
    providers = await connected_provider_ids(getattr(request.state, "tenant_id", None), getattr(user, "id", None))
    return creatable_task_types(providers)


def _draft_from_form(
    form,
    *,
    eligible_models: list[dict[str, Any]] | None = None,
    forced_task_type: str | None = None,
    allowed_task_types: tuple[str, ...] | None = None,
) -> tuple["ScenarioDraft", str | None]:
    """Build a ScenarioDraft from the posted form and resolve single-model media capabilities."""
    from app.core.analysis_constants import BUSINESS_TOPIC_PRESETS
    from app.services.ai.scenario_builder import ScenarioBuilder, ScenarioDraft
    from app.services.ai.scenario_models import resolve_single_model_ids, select_models_for_scenario
    from app.types import AnalysisType

    def _getlist(key: str) -> list[str]:
        return form.getlist(key) if hasattr(form, "getlist") else (form.get(key) or [])

    if forced_task_type is not None:
        task_type = ScenarioTaskType.normalize(forced_task_type)
    else:
        raw_task_type = (form.get("task_type") or "").strip().lower()
        if raw_task_type and raw_task_type not in ScenarioTaskType.values():
            raise ValueError("Неизвестный тип задачи сценария")
        from app.integrations.catalog.crm_gate import ensure_task_type_creatable

        ensure_task_type_creatable(raw_task_type, allowed_task_types)
        task_type = ScenarioTaskType.normalize(raw_task_type)

    if "include_media_present" in form:
        include_media = form.get("include_media") == "on"
        content_types = ScenarioBuilder.content_types_for_media(include_media)
    elif "content_types" in form:
        content_types = ScenarioBuilder.normalize_media_types([v for v in _getlist("content_types") if v])
        include_media = bool(set(content_types) - {"text"})
    else:
        include_media = True
        content_types = ScenarioBuilder.content_types_for_media(True)

    raw_analysis_types = [v for v in _getlist("analysis_types") if v]
    unknown = [v for v in raw_analysis_types if _enum_by_value(AnalysisType, v) is None]
    if unknown:
        raise ValueError(f"Неизвестный тип анализа: {', '.join(unknown)}")
    analysis_types = raw_analysis_types if task_type == "social" else []

    raw_effort = (form.get("thinking_effort") or "").strip().lower()
    if raw_effort and raw_effort not in ThinkingEffort.values():
        raise ValueError("Неизвестная глубина размышлений")
    thinking_effort = (
        ThinkingEffort.normalize(raw_effort)
        if raw_effort
        else ThinkingEffort.from_llm_strategy(form.get("llm_strategy"))
    )
    llm_strategy = ThinkingEffort(thinking_effort).to_llm_strategy(include_media)

    raw_model = (form.get("llm_model_id") or form.get("text_llm_model_id") or "").strip()
    requested_model_id: int | None = None
    if raw_model:
        if not raw_model.isdigit():
            raise ValueError("Выберите модель из списка")
        requested_model_id = int(raw_model)

    model_note: str | None = None
    text_id = image_id = video_id = None
    if requested_model_id is not None:
        if eligible_models is not None:
            eligible_ids = {m["id"] for m in eligible_models}
            if requested_model_id not in eligible_ids:
                raise ValueError("Выбранная модель недоступна в текущем пространстве")
            selection = select_models_for_scenario(
                eligible_models,
                include_media=include_media,
                selected_model_id=requested_model_id,
            )
            text_id, image_id, video_id = resolve_single_model_ids(
                selection["selected_model"], include_media=include_media
            )
            if selection["substituted"] and selection["limitation_note"]:
                model_note = selection["limitation_note"]
        else:
            text_id = requested_model_id
            image_id = requested_model_id if include_media else None
            video_id = requested_model_id if include_media else None

    try:
        scope_raw = _json_object(form.get("scope", "") or "", "Параметры анализа (scope)")
    except ValueError:
        scope_raw = {}

    if task_type == "crm":
        scope = _extract_crm_scope(scope_raw)
    elif task_type != "social":
        scope = {}
    elif "visual_scope_present" in form:
        scope = ScenarioBuilder.build_scope_template(analysis_types)
        if "sentiment" in analysis_types:
            valid_sent = {item["value"] for item in SENTIMENT_PRESETS}
            chosen_sent = [v for v in _getlist("scope_sentiment_categories") if v in valid_sent]
            scope.setdefault("sentiment", {})["categories"] = chosen_sent or ["negative", "neutral", "positive"]
        if "topics" in analysis_types:
            valid_topics = set(BUSINESS_TOPIC_PRESETS)
            chosen_topics = [v for v in _getlist("scope_topic_presets") if v in valid_topics]
            custom_topics = _parse_csv_items(form.get("scope_custom_topics"))
            topics_cfg = scope.setdefault("topics", {})
            topics_cfg["max_topics"] = _clamp_int(form.get("scope_max_topics"), 5, low=1, high=15)
            if chosen_topics:
                topics_cfg["preset_topics"] = chosen_topics
            if custom_topics:
                topics_cfg["custom_topics"] = custom_topics
        if "keywords" in analysis_types:
            kw_cfg = scope.setdefault("keywords", {})
            kw_cfg["max_keywords"] = _clamp_int(form.get("scope_max_keywords"), 15, low=3, high=40)
            custom_kw = _parse_csv_items(form.get("scope_custom_keywords"))
            if custom_kw:
                kw_cfg["custom_keywords"] = custom_kw
        if "toxicity" in analysis_types:
            level = (form.get("scope_toxicity_level") or "medium").strip().lower()
            if level not in _TOXICITY_THRESHOLD_BY_LEVEL:
                level = "medium"
            tox_cfg = scope.setdefault("toxicity", {})
            tox_cfg["level"] = level
            tox_cfg["threshold"] = _TOXICITY_THRESHOLD_BY_LEVEL[level]
        if "intent" in analysis_types:
            valid_intents = {item["value"] for item in INTENT_PRESETS}
            chosen_intents = [v for v in _getlist("scope_intent_categories") if v in valid_intents]
            custom_intents = _parse_csv_items(form.get("scope_custom_intents"))
            intent_cfg = scope.setdefault("intent", {})
            intent_cfg["intent_types"] = chosen_intents or ["purchase", "question", "complaint", "feedback"]
            if custom_intents:
                intent_cfg["custom_intents"] = custom_intents
        scope["event_based"] = form.get("scope_event_based") == "on"
        relevance_on = form.get("scope_relevance_filter") == "on"
        scope["relevance_filter"] = relevance_on
        if relevance_on:
            pct = _clamp_int(form.get("scope_min_confidence"), 70, low=50, high=90)
            scope["min_confidence"] = round(pct / 100.0, 2)
    elif not scope_raw:
        scope = ScenarioBuilder.build_scope_template(analysis_types)
    else:
        scope = ScenarioBuilder.sanitize_scope(scope_raw, analysis_types)

    if "prompt_variables_present" in form:
        selected_prompt_vars = PromptVariable.normalize_list(_getlist("prompt_variables"), task_type=task_type)
        scope["prompt_variables"] = selected_prompt_vars
    elif "prompt_variables" in scope:
        scope["prompt_variables"] = PromptVariable.normalize_list(scope.get("prompt_variables"), task_type=task_type)
    else:
        scope["prompt_variables"] = PromptVariable.default_for_task_type(task_type)

    if task_type != "social":
        from app.services.ai.scenario_capabilities import task_type_focus_catalog

        allowed_focus = {item["value"] for item in task_type_focus_catalog().get(task_type, [])}
        if "focus_options_present" in form:
            scope["focus_options"] = [v for v in _getlist("focus_options") if v in allowed_focus]
        elif isinstance(scope_raw.get("focus_options"), list):
            scope["focus_options"] = [v for v in scope_raw["focus_options"] if v in allowed_focus]
    else:
        scope.pop("focus_options", None)

    def _opt_prompt(key: str) -> str | None:
        return (form.get(key) or "").strip() or None

    return (
        ScenarioDraft(
            name=form.get("name", "").strip()[:255],
            description=form.get("description", "").strip() or None,
            task_type=task_type,
            thinking_effort=thinking_effort,
            is_active=form.get("is_active") == "on",
            is_default=False,
            content_types=content_types,
            analysis_types=analysis_types,
            scope=scope,
            base_prompt=_opt_prompt("base_prompt"),
            media_overrides={
                media: prompt
                for media, prompt in (
                    ("image", _opt_prompt("media_overrides_image")),
                    ("video", _opt_prompt("media_overrides_video")),
                    ("audio", _opt_prompt("media_overrides_audio")),
                )
                if prompt
            },
            summary_prompt=_opt_prompt("summary_prompt"),
            llm_strategy=llm_strategy,
            text_llm_model_id=text_id,
            image_llm_model_id=image_id,
            video_llm_model_id=video_id,
            max_tokens=None,
        ),
        model_note,
    )


def _prompt_warnings(draft: "ScenarioDraft") -> list[str]:
    """Unknown prompt variables across the draft's prompt fields."""
    from app.services.ai.prompt_variables import PromptVariables

    def _message(label: str, prompt: str) -> str | None:
        unknown = PromptVariables.validate_prompt(prompt)
        if not unknown:
            return None
        names = ", ".join(f"{{{name}}}" for name in unknown)
        return f"{label}: незнакомые переменные {names} — не будут подставлены при анализе"

    return [
        m
        for m in (
            _message("Промпт анализа", draft.base_prompt),
            _message("Сводный промпт", draft.summary_prompt),
            *[
                _message(f"Переопределение для {media}", prompt)
                for media, prompt in (draft.media_overrides or {}).items()
            ],
        )
        if m
    ]


async def _remember_preferences(request: Request, scenario) -> None:
    """Store non-secret choices this scenario was saved with as defaults for the next one."""
    from app.services.ai import scenario_prefs
    from app.services.ai.scenario_builder import ScenarioBuilder

    try:
        draft = ScenarioBuilder.draft_from_scenario(scenario)
        actor = _request_memory_actor(request)
        await scenario_prefs.remember(
            actor_user_id=actor[0] if actor else None,
            is_owner=actor[1] if actor else False,
            brands=(draft.scope or {}).get("competitor", {}).get("competitor_list") or [],
        )
    except Exception:  # noqa: BLE001 — preferences are a convenience, not the work
        logger.warning("Could not store scenario preferences", exc_info=True)


async def _editor_page(
    request: Request,
    *,
    draft,
    create: bool,
    scenario_id: int | None = None,
    initial_template_slug: str | None = None,
    duplicate_from_name: str | None = None,
    scenario_meta: dict[str, Any] | None = None,
):
    """Render progressive creation wizard (`create=True`) or classic tabbed editor (`create=False`)."""
    from app.core.analysis_constants import ANALYSIS_TYPE_DEFAULTS, BUSINESS_TOPIC_PRESETS
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.services.ai.scenario_capabilities import social_analysis_catalog, task_type_focus_catalog
    from app.services.ai.scenario_models import select_models_for_scenario
    from app.services.ai.scenario_prompt_composer import prompt_specs_for_ui
    from app.services.ai.scenario_templates import load_templates
    from app.types import AnalysisType
    from app.web.account_limits import picker_limits

    perms = getattr(request.state, "web_perms", None)
    all_models = await _load_models_for_request(request, wired_model_id=draft.llm_model_id)
    initial_selected = draft.llm_model_id
    model_selection = select_models_for_scenario(
        all_models,
        include_media=draft.include_media,
        selected_model_id=initial_selected,
    )
    if create and initial_selected is None and model_selection["recommended_model_id"] is not None:
        initial_selected = model_selection["recommended_model_id"]

    # Exclude raw classifiers/dead models unless already wired, keeping full catalog for instant JS switching.
    from app.services.ai.model_suitability import is_classifier_like, never_succeeded

    visible_models = [
        model
        for model in all_models
        if model["id"] == draft.llm_model_id
        or not (
            is_classifier_like(model["model_id"], model["name"])
            or never_succeeded(model["use_count"], model["fail_count"])
        )
    ]

    usage = None
    canonical_sync_tasks: list[dict[str, Any]] = []
    if not create and scenario_id is not None:
        usage_map = await _scenario_usage_map(request, only_scenario_id=scenario_id)
        active_tasks = usage_map.get(scenario_id, [])
        if active_tasks:
            usage = {
                "total": len(active_tasks),
                "tasks": active_tasks[:10],
            }
            canonical_sync_tasks = [t for t in active_tasks if t.get("is_canonical")]

    offered_types = set(await _creatable_task_types(request))
    if draft.task_type and not create:
        offered_types.add(ScenarioTaskType.normalize(draft.task_type))
    task_types = [
        {"value": tt.value, "label": tt.label, "description": tt.description}
        for tt in ScenarioTaskType.ordered()
        if tt.value in offered_types
    ]
    thinking_efforts = [{"value": eff.value, "label": eff.label, "hint": eff.hint} for eff in ThinkingEffort.ordered()]
    social_catalog = social_analysis_catalog()
    focus_catalog = task_type_focus_catalog()
    prompt_specs = prompt_specs_for_ui()
    base_templates = (
        [tpl for tpl in await load_templates() if ScenarioTaskType.normalize(tpl.get("task_type")) in offered_types]
        if create
        else []
    )

    model_options = [
        (
            str(m["id"]),
            m["name"],
            f"{m['source_label']} · {m['capability_label']}",
        )
        for m in model_selection["models"]
    ]
    effort_options = [(eff["value"], eff["label"], eff["hint"]) for eff in thinking_efforts]
    task_type_options = [(tt["value"], tt["label"], tt["description"]) for tt in task_types]
    visual_scope = _extract_visual_scope(draft.scope)
    visual_scope_meta = {
        "sentiment": list(SENTIMENT_PRESETS),
        "businessTopics": list(BUSINESS_TOPIC_PRESETS),
        "toxicityLevels": list(TOXICITY_LEVELS),
        "intents": list(INTENT_PRESETS),
    }

    editor_config = {
        "create": create,
        "scenarioId": scenario_id,
        "initialTemplateSlug": initial_template_slug or "",
        "isDuplicateDraft": bool(duplicate_from_name),
        "duplicateFromName": duplicate_from_name or "",
        "taskType": draft.task_type,
        "includeMedia": draft.include_media,
        "selectedModelId": str(initial_selected) if initial_selected else "",
        "thinkingEffort": draft.thinking_effort,
        "selectedPromptVariables": draft.prompt_variables,
        "selectedFocusOptions": draft.focus_options,
        "selectedAnalysisTypes": list(draft.analysis_types or []),
        "visualScope": visual_scope,
        "visualScopeMeta": visual_scope_meta,
        "models": visible_models,
        "initialLimitationNote": model_selection.get("limitation_note") or "",
        "promptSpecs": prompt_specs,
        "taskTypeLabels": {tt["value"]: tt["label"] for tt in task_types},
        "taskTypeDescriptions": {tt["value"]: tt["description"] for tt in task_types},
        "effortHints": {eff["value"]: eff["hint"] for eff in thinking_efforts},
        "effortLabels": {eff["value"]: eff["label"] for eff in thinking_efforts},
        "socialPlatforms": social_catalog["platforms"],
        "availableVariables": ScenarioBuilder.base_variables(),
        "analysisDefaults": ANALYSIS_TYPE_DEFAULTS,
        "allAnalysisTypes": [at.db_value for at in AnalysisType],
        "templates": [
            {
                "slug": tpl["slug"],
                "name": tpl["name"],
                "description": tpl["description"],
                "task_type": tpl["task_type"],
                "task_type_label": tpl["task_type_label"],
                "thinking_effort": tpl["thinking_effort"],
                "include_media": tpl["include_media"],
                "analysis_types": tpl["analysis_types"],
                "prompt_variables": tpl["prompt_variables"],
                "scope": tpl["scope"],
                "visual_scope": _extract_visual_scope(tpl.get("scope")),
                "base_prompt": tpl["base_prompt"],
            }
            for tpl in base_templates
        ],
    }

    return render(
        request,
        "web/scenario_wizard.html",
        section="scenarios",
        show_preview_step=perms is not None and perms.is_superuser_role,
        create=create,
        scenario_id=scenario_id,
        scenario_meta=scenario_meta,
        initial_template_slug=initial_template_slug,
        duplicate_from_name=duplicate_from_name,
        can_delete=perms_can(request, "agentscenario", "delete"),
        usage=usage,
        canonical_sync_tasks=canonical_sync_tasks,
        draft=draft,
        selected_model_id=initial_selected,
        task_types=task_types,
        task_type_options=task_type_options,
        thinking_efforts=thinking_efforts,
        effort_options=effort_options,
        model_options=model_options,
        social_catalog=social_catalog,
        focus_catalog=focus_catalog,
        prompt_specs=prompt_specs,
        base_templates=base_templates,
        visual_scope=visual_scope,
        visual_scope_meta=visual_scope_meta,
        llm_models=visible_models,
        model_limits=await picker_limits(request, visible_models),
        model_selection=model_selection,
        editor_config=editor_config,
        pretty_json=_pretty_json,
    )


@router.post("/new")
async def scenario_create(
    request: Request,
    name: str = Form(...),
    token: str = Form("", alias="_csrf"),
):
    """Create a scenario from the single-page editor and compose the prompt when omitted."""
    from app.services.ai.scenario import PlanLimitError, scenario_service
    from app.services.ai.scenario_prompt_composer import compose_scenario_prompt

    back = "/scenarios/new"
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(back, status_code=302)

    denied = guard_web(request, "agentscenario", "create", back=back)
    if denied is not None:
        return denied

    form = await request.form()
    eligible_models = await _load_models_for_request(request)
    try:
        draft, model_note = _draft_from_form(
            form, eligible_models=eligible_models, allowed_task_types=await _creatable_task_types(request)
        )
    except ValueError as e:
        add_flash(request, "error", str(e))
        return RedirectResponse(back, status_code=302)

    if not draft.name.strip():
        add_flash(request, "error", "Введите название сценария")
        return RedirectResponse(back, status_code=302)

    if draft.task_type == "crm" and "crm" not in (draft.scope or {}):
        template_slug = str(form.get("template_slug", "") or "").strip()
        if template_slug:
            from app.services.ai.scenario_templates import expand_template_async

            try:
                tpl_draft = await expand_template_async(template_slug)
            except ValueError:
                tpl_draft = None
            if tpl_draft is not None and tpl_draft.task_type == "crm":
                crm_scope = _extract_crm_scope(tpl_draft.scope)
                draft.scope = {**crm_scope, **(draft.scope or {})}

    raw_prompt = (draft.base_prompt or "").strip()
    composed_prompt, _used_llm = await compose_scenario_prompt(
        name=draft.name,
        description=draft.description,
        task_type=draft.task_type,
        user_prompt=raw_prompt,
        analysis_types=draft.analysis_types,
        focus_options=draft.focus_options,
        include_media=draft.include_media,
        thinking_effort=draft.thinking_effort,
        selected_model_id=draft.llm_model_id,
    )
    draft.base_prompt = composed_prompt

    if model_note:
        add_flash(request, "info", model_note)
    for warning in _prompt_warnings(draft):
        add_flash(request, "warning", warning)

    try:
        scenario = await scenario_service.create_scenario(
            name=draft.name,
            description=draft.description,
            task_type=draft.task_type,
            thinking_effort=draft.thinking_effort,
            tenant_id=request.state.tenant_id,
            analysis_types=draft.analysis_types,
            content_types=draft.content_types,
            scope=draft.scope,
            base_prompt=draft.base_prompt,
            media_overrides=draft.media_overrides,
            summary_prompt=draft.summary_prompt,
            is_active=draft.is_active,
            is_default=False,
            max_tokens=None,
            llm_strategy=draft.llm_strategy,
            text_llm_model_id=draft.text_llm_model_id,
            image_llm_model_id=draft.image_llm_model_id,
            video_llm_model_id=draft.video_llm_model_id,
        )
    except (PlanLimitError, ScenarioSchemaError) as e:
        add_flash(request, "error", str(e))
        return RedirectResponse(back, status_code=302)

    if not raw_prompt:
        add_flash(request, "info", "Промпт для агента сформирован при сохранении")
    add_flash(request, "success", f"Сценарий «{scenario.name}» создан")
    await _remember_preferences(request, scenario)
    return RedirectResponse(f"/scenarios/{scenario.id}", status_code=302)


@router.post("/{scenario_id}")
async def scenario_save(
    request: Request,
    scenario_id: int,
    token: str = Form("", alias="_csrf"),
):
    """Persist edits from the single-page scenario editor and compose prompt if omitted."""
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.services.ai.scenario_prompt_composer import compose_scenario_prompt

    back = f"/scenarios/{scenario_id}"
    if getattr(request, "query_params", {}).get("embedded") == "1":
        back += "?embedded=1"

    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(back, status_code=302)

    denied = guard_web(request, "agentscenario", "update", back=back)
    if denied is not None:
        return denied

    scenario = await _own_scenario(request, scenario_id)
    if scenario is None:
        add_flash(request, "error", "Сценарий не найден")
        return RedirectResponse("/scenarios", status_code=302)

    form = await request.form()
    eligible_models = await _load_models_for_request(
        request,
        wired_model_id=scenario.text_llm_model_id or scenario.image_llm_model_id or scenario.video_llm_model_id,
    )
    locked_task_type = ScenarioTaskType.normalize(getattr(scenario, "task_type", None))
    try:
        draft, model_note = _draft_from_form(
            form,
            eligible_models=eligible_models,
            forced_task_type=locked_task_type,
        )
    except ValueError as e:
        add_flash(request, "error", str(e))
        return RedirectResponse(back, status_code=302)

    if not draft.name.strip():
        add_flash(request, "error", "Введите название сценария")
        return RedirectResponse(back, status_code=302)

    if draft.task_type == "social":
        if "visual_scope_present" in form:
            preserved_non_analysis = {
                k: v
                for k, v in (scenario.scope or {}).items()
                if k
                not in {
                    "sentiment",
                    "topics",
                    "keywords",
                    "toxicity",
                    "intent",
                    "event_based",
                    "relevance_filter",
                    "min_confidence",
                    "prompt_variables",
                    "focus_options",
                }
            }
            merged_scope = {**preserved_non_analysis, **draft.scope}
        else:
            merged_scope = {**(scenario.scope or {}), **draft.scope}
        merged_scope["prompt_variables"] = draft.prompt_variables
        merged_scope.pop("focus_options", None)
        draft.scope = ScenarioBuilder.sanitize_scope(merged_scope, draft.analysis_types)
    elif draft.task_type == "crm":
        preserved_crm = {**_extract_crm_scope(scenario.scope), **_extract_crm_scope(draft.scope)}
        draft.scope = {
            **preserved_crm,
            "prompt_variables": draft.prompt_variables,
            **({"focus_options": draft.focus_options} if draft.focus_options else {}),
        }
    else:
        draft.scope = {
            "prompt_variables": draft.prompt_variables,
            **({"focus_options": draft.focus_options} if draft.focus_options else {}),
        }

    raw_prompt = (draft.base_prompt or "").strip()
    composed_prompt, _used_llm = await compose_scenario_prompt(
        name=draft.name,
        description=draft.description,
        task_type=draft.task_type,
        user_prompt=raw_prompt,
        analysis_types=draft.analysis_types,
        focus_options=draft.focus_options,
        include_media=draft.include_media,
        thinking_effort=draft.thinking_effort,
        selected_model_id=draft.llm_model_id,
    )
    draft.base_prompt = composed_prompt
    # Preserve existing legacy is_default / max_tokens columns only when already stored;
    # UI never edits or exposes them.
    draft.is_default = bool(scenario.is_default)
    draft.max_tokens = scenario.max_tokens

    if model_note:
        add_flash(request, "info", model_note)
    for warning in _prompt_warnings(draft):
        add_flash(request, "warning", warning)

    try:
        validate_scenario_values(
            {"output_schema": scenario.output_schema, "analysis_types": draft.analysis_types, "scope": draft.scope}
        )
    except ScenarioSchemaError as error:
        add_flash(request, "error", str(error))
        return RedirectResponse(back, status_code=302)

    ScenarioBuilder.apply_draft(scenario, draft)
    await AgentScenario.objects.update_by_id(
        scenario.id,
        name=scenario.name,
        description=scenario.description,
        task_type=scenario.task_type,
        thinking_effort=scenario.thinking_effort,
        content_types=scenario.content_types,
        analysis_types=scenario.analysis_types,
        scope=scenario.scope,
        is_active=scenario.is_active,
        is_default=scenario.is_default,
        max_tokens=scenario.max_tokens,
        base_prompt=scenario.base_prompt,
        media_overrides=scenario.media_overrides,
        summary_prompt=scenario.summary_prompt,
        llm_strategy=scenario.llm_strategy,
        text_llm_model_id=scenario.text_llm_model_id,
        image_llm_model_id=scenario.image_llm_model_id,
        video_llm_model_id=scenario.video_llm_model_id,
    )
    if not raw_prompt:
        add_flash(request, "info", "Промпт для агента сформирован при сохранении")
    add_flash(request, "success", f"Сценарий «{draft.name}» сохранён")

    sync_raw_ids = form.getlist("sync_task_ids") if hasattr(form, "getlist") else []
    sync_task_ids = [
        int(str(raw).strip()) for raw in sync_raw_ids if str(raw).strip().isdigit() and int(str(raw).strip()) > 0
    ]
    if sync_task_ids and form.get("sync_apply") != "0":
        from app.services.execution_plan_contracts import ExecutionPlanError
        from app.services.task_execution_plans import execution_plan_service

        try:
            sync_result = await execution_plan_service.sync_scenario_to_tasks(
                scenario.id,
                task_ids=sync_task_ids,
                source="scenario_sync",
            )
            synced = sync_result.get("synced") or []
            skipped = sync_result.get("skipped") or []
            if synced:
                add_flash(request, "success", f"Обновлены активные задачи: {len(synced)}")
            if skipped:
                reasons = "; ".join(f"#{item['task_id']} ({item['reason_label']})" for item in skipped[:5])
                if len(skipped) > 5:
                    reasons += f" и ещё {len(skipped) - 5}"
                add_flash(request, "warning", f"Пропущены задачи ({len(skipped)}): {reasons}")
        except (ExecutionPlanError, PermissionError) as err:
            add_flash(request, "warning", f"Сценарий сохранён, но не удалось обновить задачи: {err}")

    await _remember_preferences(request, scenario)
    return RedirectResponse(back, status_code=302)
