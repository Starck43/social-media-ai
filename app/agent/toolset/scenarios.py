"""Tools: read, match, model-filter, create, clone, and edit scenarios of the workspace."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any, Optional

from app.agent.tools import tool
from app.types import ScenarioTaskType, ThinkingEffort

WRITABLE_FIELDS: tuple[str, ...] = (
    "name",
    "description",
    "task_type",
    "thinking_effort",
    "include_media",
    "llm_model_id",
    "content_types",
    "analysis_types",
    "scope",
    "base_prompt",
    "media_overrides",
    "summary_prompt",
    "is_active",
    "llm_strategy",
    "text_llm_model_id",
    "image_llm_model_id",
    "video_llm_model_id",
)


def _brief(scenario: Any) -> dict[str, Any]:
    """Short form returned by `scenario_list` and write tools."""
    from app.services.ai.scenario_builder import ScenarioBuilder

    task_type = ScenarioTaskType.normalize(getattr(scenario, "task_type", None))
    effort = ThinkingEffort.normalize(
        getattr(scenario, "thinking_effort", None)
        or ThinkingEffort.from_llm_strategy(getattr(scenario, "llm_strategy", None))
    )
    media = set(ScenarioBuilder.media_types_for(list(getattr(scenario, "content_types", None) or [])))
    include_media = bool(media - {"text"}) if media else False
    return {
        "id": scenario.id,
        "name": scenario.name,
        "description": scenario.description or "",
        "task_type": task_type,
        "task_type_label": ScenarioTaskType(task_type).label,
        "thinking_effort": effort,
        "include_media": include_media,
        "llm_model_id": scenario.text_llm_model_id or scenario.image_llm_model_id or scenario.video_llm_model_id,
        "is_active": scenario.is_active,
        "analysis_types": list(scenario.analysis_types or []),
        "content_types": list(scenario.content_types or []),
    }


def _full(scenario: Any) -> dict[str, Any]:
    """Full stored scenario configuration including prompts."""
    return {
        **_brief(scenario),
        "scope": scenario.scope or {},
        "base_prompt": scenario.base_prompt or "",
        "media_overrides": dict(scenario.media_overrides or {}),
        "summary_prompt": scenario.summary_prompt or "",
    }


async def _creatable_for_actor() -> tuple[str, ...]:
    """Task types the acting user may set: `crm` needs a verified CRM connection of the actor."""
    from app.core.permissions import get_current_user
    from app.core.tenant_context import current_tenant_id
    from app.integrations.catalog.crm_gate import connected_provider_ids, creatable_task_types

    user = get_current_user()
    providers = await connected_provider_ids(current_tenant_id(), getattr(user, "id", None))
    return creatable_task_types(providers)


def _validate(changes: dict[str, Any]) -> dict[str, Any]:
    """Check enum values in a change set, raising on anything unknown."""
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.services.ai.scenario_templates import _enum_values
    from app.types import AnalysisType

    checked = dict(changes)
    if "task_type" in checked:
        raw_tt = str(checked["task_type"] or "").strip().lower()
        if raw_tt not in ScenarioTaskType.values():
            raise ValueError(
                f"Неизвестный тип задачи: {checked['task_type']}. Доступные: {', '.join(ScenarioTaskType.values())}"
            )
        checked["task_type"] = raw_tt

    if "thinking_effort" in checked:
        raw_eff = str(checked["thinking_effort"] or "").strip().lower()
        if raw_eff not in ThinkingEffort.values():
            raise ValueError(
                f"Неизвестная глубина размышлений: {checked['thinking_effort']}. "
                f"Доступные: {', '.join(ThinkingEffort.values())}"
            )
        checked["thinking_effort"] = raw_eff

    if "include_media" in checked and checked["include_media"] is not None:
        include_media = bool(checked.pop("include_media"))
        checked["content_types"] = ScenarioBuilder.content_types_for_media(include_media)
    elif "content_types" in checked:
        checked["content_types"] = ScenarioBuilder.normalize_media_types(checked["content_types"])

    if "analysis_types" in checked:
        checked["analysis_types"] = _enum_values(checked["analysis_types"], AnalysisType, "тип анализа")
    return checked


def _reject_targets_in_scope(scope: dict[str, Any]) -> None:
    """Reject specific targets in scenario scope; targets belong on task payload."""
    from app.services.ai.param_registry import target_params_in_scope

    found = target_params_in_scope(scope)
    if found:
        raise ValueError(
            "Конкретные цели анализа хранятся в задаче (payload: brands, competitors, "
            "hashtags, influencer_names, keywords_list, topic_list), а не в сценарии — сценарий "
            "это методика. Укажите цели при создании задачи (work_task_publish). Найдено в scope: " + ", ".join(found)
        )


def _unknown_variables(draft: Any) -> list[str]:
    """Placeholders in a draft's prompts that no known variable will fill."""
    from app.services.ai.scenario_builder import ScenarioBuilder

    unknown: list[str] = []
    for prompt in (draft.base_prompt, draft.summary_prompt, *(draft.media_overrides or {}).values()):
        for name in ScenarioBuilder.unknown_variables(prompt or ""):
            if name not in unknown:
                unknown.append(name)
    return unknown


def _prompt_warnings(draft: Any) -> list[str]:
    """Warn on missing task payload placeholder or unknown prompt variables."""
    warnings: list[str] = []
    selected_vars = set(getattr(draft, "prompt_variables", []) or [])
    has_payload_var = "payload_instruction" in selected_vars or (
        bool(draft.base_prompt) and "{payload_instruction}" in draft.base_prompt
    )
    if draft.base_prompt and not has_payload_var:
        warnings.append(
            "Промпт не содержит {payload_instruction}; сценарий не получит конкретные цели и условия из задачи."
        )
    if draft.task_type == "social":
        from app.services.ai.param_registry import missing_target_params

        missing = missing_target_params(draft.analysis_types, {})
        if missing:
            warnings.append("При создании задачи укажите цели для сценария: " + ", ".join(missing))
    unknown = _unknown_variables(draft)
    if unknown:
        warnings.append("Неизвестные переменные промпта останутся незаполненными: " + ", ".join(unknown))
    return warnings


async def _save_preferences(draft: Any) -> dict[str, Any]:
    """Remember non-secret competitor preferences after a scenario write."""
    from app.services.ai import scenario_prefs

    prefs: dict[str, Any] = {}
    competitor = (draft.scope or {}).get("competitor") or {}
    brands = competitor.get("brand_names") or competitor.get("competitor_list") or []
    if brands:
        prefs["brands"] = [str(b) for b in brands]
    return await scenario_prefs.remember(**prefs) if prefs else {}


async def _actor_model_context() -> tuple[int | None, str | None]:
    """Resolve current acting user_id and tenant plan for eligible model lookup."""
    from app.core.permissions import get_current_user
    from app.core.tenant_context import current_tenant_id
    from app.models.managers.tenant_manager import tenants

    user = get_current_user()
    user_id = getattr(user, "id", None) if user is not None else None
    tid = current_tenant_id()
    plan = None
    if tid is not None:
        try:
            tenant = await tenants.get(id=tid)
            plan = getattr(tenant, "plan", None) if tenant is not None else None
        except Exception:
            plan = None
    return (user_id if isinstance(user_id, int) else None), plan


async def _resolve_model_for_tool(
    *,
    include_media: bool,
    requested_model_id: int | None,
    wired_model_id: int | None = None,
) -> tuple[int | None, int | None, int | None, str | None]:
    """Filter/validate workspace models and map single choice onto (text, image, video) IDs."""
    from app.services.ai.scenario_models import (
        load_workspace_scenario_models,
        resolve_single_model_ids,
        select_models_for_scenario,
    )

    user_id, plan = await _actor_model_context()
    models = await load_workspace_scenario_models(user_id=user_id, tenant_plan=plan, wired_model_id=wired_model_id)
    if requested_model_id is not None:
        if not models or requested_model_id not in {m["id"] for m in models}:
            raise ValueError(f"Модель №{requested_model_id} недоступна в текущем пространстве")
    selection = select_models_for_scenario(
        models,
        include_media=include_media,
        selected_model_id=requested_model_id,
    )
    if requested_model_id is None and not models:
        return None, None, None, None
    chosen = selection["selected_model"]
    text_id, image_id, video_id = resolve_single_model_ids(chosen, include_media=include_media)
    return text_id, image_id, video_id, selection.get("limitation_note")


def _draft_from_fields(fields: dict[str, Any]) -> Any:
    """Build a ScenarioDraft from explicit tool arguments."""
    from app.services.ai.scenario_builder import ScenarioBuilder, ScenarioDraft

    checked = _validate(fields)
    task_type = checked.get("task_type") or ScenarioTaskType.SOCIAL.value
    thinking_effort = checked.get("thinking_effort") or ThinkingEffort.MEDIUM.value
    analysis_types = (checked.get("analysis_types") or []) if task_type == "social" else []
    content_types = checked.get("content_types")
    if not content_types:
        content_types = ScenarioBuilder.content_types_for_media(True)
    include_media = bool(set(ScenarioBuilder.media_types_for(content_types)) - {"text"})
    scope = (
        (checked.get("scope") or ScenarioBuilder.build_scope_template(analysis_types)) if task_type == "social" else {}
    )
    _reject_targets_in_scope(scope)
    return ScenarioDraft(
        name=(checked.get("name") or "").strip()[:255],
        description=checked.get("description"),
        task_type=task_type,
        thinking_effort=thinking_effort,
        is_active=True,
        is_default=False,
        content_types=content_types,
        analysis_types=analysis_types,
        scope=ScenarioBuilder.sanitize_scope(scope, analysis_types),
        base_prompt=checked.get("base_prompt"),
        media_overrides=dict(checked.get("media_overrides") or {}),
        summary_prompt=checked.get("summary_prompt"),
        llm_strategy=ThinkingEffort(thinking_effort).to_llm_strategy(include_media),
        text_llm_model_id=checked.get("llm_model_id") or checked.get("text_llm_model_id"),
        image_llm_model_id=checked.get("image_llm_model_id"),
        video_llm_model_id=checked.get("video_llm_model_id"),
    )


@tool(
    name="scenario_list",
    description=(
        "Показать список сценариев, сгруппированный по типу задачи (task_type): id, название, описание, "
        "группа, медиарежим, глубина размышлений, модель, активен ли."
    ),
    parameters={
        "type": "object",
        "properties": {
            "only_active": {"type": "boolean", "description": "Только активные (по умолчанию true)"},
            "task_type": {
                "type": "string",
                "enum": ["social", "mail", "documents", "general"],
                "description": "Фильтр по группе типа задачи (необязательно)",
            },
        },
        "required": [],
    },
    required_permission="analysis.scenario.view",
)
async def scenario_list(only_active: bool = True, task_type: Optional[str] = None) -> list[dict[str, Any]]:
    from app.models import AgentScenario

    qs = AgentScenario.objects.filter(is_active=True) if only_active else AgentScenario.objects.all()
    if task_type:
        norm = ScenarioTaskType.normalize(task_type, default="")
        if norm:
            qs = qs.filter(task_type=norm)
    rows = await qs.order_by(AgentScenario.task_type, AgentScenario.name)
    return [_brief(s) for s in rows]


@tool(
    name="scenario_get",
    description=(
        "Показать все поля сценария по id: группа task_type, глубина размышлений, поддержка медиа, "
        "выбранная модель, направления анализа, параметры (scope) и тексты промптов."
    ),
    parameters={
        "type": "object",
        "properties": {"id": {"type": "integer", "description": "ID сценария"}},
        "required": ["id"],
    },
    required_permission="analysis.scenario.view",
)
async def scenario_get(id: int) -> dict[str, Any]:
    from app.models import AgentScenario

    scenario = await AgentScenario.objects.get(id=int(id))
    if scenario is None:
        return {"error": f"Сценарий {id} не найден"}
    return _full(scenario)


@tool(
    name="scenario_models",
    description=(
        "Показать доступные модели (по тарифу и свои), отфильтрованные и отсортированные под режим анализа "
        "(include_media=true для текста+медиа, false для только текста), с рекомендуемой моделью и "
        "предупреждением об ограничениях, если медиа поддерживается не полностью."
    ),
    parameters={
        "type": "object",
        "properties": {
            "include_media": {
                "type": "boolean",
                "description": "Нужен ли анализ изображений и видео (по умолчанию true)",
            },
        },
        "required": [],
    },
    required_permission="analysis.scenario.view",
)
async def scenario_models(include_media: bool = True) -> dict[str, Any]:
    from app.services.ai.scenario_models import load_workspace_scenario_models, select_models_for_scenario

    user_id, plan = await _actor_model_context()
    models = await load_workspace_scenario_models(user_id=user_id, tenant_plan=plan)
    selection = select_models_for_scenario(models, include_media=bool(include_media))
    return {
        "include_media": bool(include_media),
        "recommended_model_id": selection["recommended_model_id"],
        "limitation_note": selection["limitation_note"],
        "models": [
            {
                "id": m["id"],
                "name": m["name"],
                "provider_name": m["provider_name"],
                "source_label": m["source_label"],
                "capability_label": m["capability_label"],
                "media_tier": m["media_tier"],
            }
            for m in selection["models"]
        ],
    }


@tool(
    name="scenario_match",
    description=(
        "Подобрать похожий существующий сценарий или шаблон под цель пользователя для задачи. "
        "Возвращает подходящие сценарии (для повторного использования или клонирования с уточнениями), "
        "подходящие шаблоны и рекомендуемое действие (reuse / clone_and_adapt / create_new)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "goal": {"type": "string", "description": "Цель задачи или анализа своими словами"},
            "task_type": {
                "type": "string",
                "enum": ["social", "mail", "documents", "general"],
                "description": "Предполагаемый тип задачи (если известен)",
            },
            "include_media": {"type": "boolean", "description": "Нужен ли анализ медиафайлов"},
        },
        "required": ["goal"],
    },
    required_permission="analysis.scenario.view",
)
async def scenario_match(
    goal: str,
    task_type: Optional[str] = None,
    include_media: Optional[bool] = None,
) -> dict[str, Any]:
    from app.models import AgentScenario
    from app.services.ai.scenario_templates import load_templates

    norm_task_type = ScenarioTaskType.normalize(task_type, default="") if task_type else ""
    tokens = {tok[:5] for tok in re.findall(r"[a-zа-яё0-9]{3,}", (goal or "").casefold())}

    rows = await AgentScenario.objects.filter(is_active=True).order_by(AgentScenario.name)
    scored: list[dict[str, Any]] = []
    for row in rows:
        brief = _brief(row)
        if norm_task_type and brief["task_type"] != norm_task_type:
            continue
        haystack = " ".join(
            [
                brief["name"],
                brief["description"],
                " ".join(brief["analysis_types"]),
                (getattr(row, "base_prompt", None) or "")[:300],
            ]
        ).casefold()
        row_tokens = {tok[:5] for tok in re.findall(r"[a-zа-яё0-9]{3,}", haystack)}
        overlap = tokens & row_tokens
        score = len(overlap)
        if norm_task_type and brief["task_type"] == norm_task_type:
            score += 1
        if include_media is not None and brief["include_media"] == include_media:
            score += 1
        if score > 0 or not tokens:
            scored.append(
                {
                    **brief,
                    "score": score,
                    "match_reason": (
                        f"Совпадают смыслы ({len(overlap)}) и тип задачи «{brief['task_type_label']}»"
                        if overlap
                        else f"Подходит по группе «{brief['task_type_label']}»"
                    ),
                }
            )

    scored.sort(key=lambda item: (item["score"], item["id"]), reverse=True)
    top_matches = scored[:5]

    template_candidates = []
    for tpl in await load_templates(task_type=norm_task_type or None):
        haystack = f"{tpl['name']} {tpl['description']} {' '.join(tpl['analysis_types'])}".casefold()
        tpl_tokens = {tok[:5] for tok in re.findall(r"[a-zа-яё0-9]{3,}", haystack)}
        t_score = len(tokens & tpl_tokens) + (1 if norm_task_type and tpl["task_type"] == norm_task_type else 0)
        template_candidates.append(
            {
                "key": tpl["key"],
                "name": tpl["name"],
                "description": tpl["description"],
                "task_type": tpl["task_type"],
                "thinking_effort": tpl["thinking_effort"],
                "include_media": tpl["include_media"],
                "analysis_types": tpl["analysis_types"],
                "score": t_score,
            }
        )
    template_candidates.sort(key=lambda item: item["score"], reverse=True)

    best_score = top_matches[0]["score"] if top_matches else 0
    if best_score >= 3:
        action = "reuse"
    elif top_matches:
        action = "clone_and_adapt"
    else:
        action = "create_new"

    return {
        "recommended_action": action,
        "matches": top_matches,
        "template_matches": template_candidates[:3],
    }


@tool(
    name="scenario_templates",
    description=(
        "Показать готовые шаблоны сценариев для разных типов задач: ключ, название, описание, группа task_type, "
        "типы контента и анализа. Возьми подходящий шаблон, если он есть."
    ),
    parameters={"type": "object", "properties": {}, "required": []},
    required_permission="analysis.scenario.view",
)
async def scenario_templates() -> dict[str, Any]:
    from app.services.ai.scenario_templates import load_templates

    items = await load_templates()
    return {
        "templates": [
            {
                "key": t["key"],
                "name": t["name"],
                "description": t["description"],
                "task_type": t["task_type"],
                "thinking_effort": t["thinking_effort"],
                "include_media": t["include_media"],
                "content_types": t["content_types"],
                "analysis_types": t["analysis_types"],
                "prompt_variables": t["prompt_variables"],
            }
            for t in items
        ]
    }


@tool(
    name="scenario_suggest_prompt",
    description=(
        "Сформировать текст промпта анализа по описанию задачи, типу задачи и опциям. "
        "Возвращает готовый base_prompt (с fallback на структурированный шаблон, если модель недоступна)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "description": {"type": "string", "description": "Задача своими словами: что анализировать и зачем"},
            "task_type": {
                "type": "string",
                "enum": ["social", "mail", "documents", "general"],
                "description": "Тип задачи (по умолчанию social)",
            },
        },
        "required": ["description"],
    },
    required_permission="analysis.scenario.view",
)
async def scenario_suggest_prompt(description: str, task_type: str = "social") -> dict[str, Any]:
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.services.ai.scenario_prompt_suggest import suggest_base_prompt

    prompt = await suggest_base_prompt(description)
    if not prompt:
        return {
            "ok": False,
            "message": "Модель сейчас недоступна — предложи владельцу написать промпт вручную.",
        }
    return {
        "ok": True,
        "unknown_variables": ScenarioBuilder.unknown_variables(prompt),
        "preview": prompt if len(prompt) <= 400 else prompt[:400] + "…",
        "warnings": (
            []
            if "{payload_instruction}" in prompt
            else ["Промпт не содержит {payload_instruction}; добавьте его, чтобы использовать цели из задачи."]
        ),
    }


@tool(
    name="scenario_validate_prompt",
    description=(
        "Проверить текст промпта анализа: вернуть неизвестные переменные вида {foo}, "
        "которые не подставятся при анализе."
    ),
    parameters={
        "type": "object",
        "properties": {"prompt": {"type": "string", "description": "Текст промпта для проверки"}},
        "required": ["prompt"],
    },
    required_permission="analysis.scenario.view",
)
async def scenario_validate_prompt(prompt: str) -> dict[str, Any]:
    from app.services.ai.scenario_builder import ScenarioBuilder

    unknown = ScenarioBuilder.unknown_variables(prompt or "")
    return {
        "ok": not unknown,
        "unknown_variables": unknown,
        "available_variables": sorted(ScenarioBuilder.base_variables()),
        "warnings": (
            []
            if "{payload_instruction}" in (prompt or "")
            else ["Промпт не содержит {payload_instruction}; цели из задачи не попадут в этот текст явно."]
        ),
    }


@tool(
    name="scenario_create",
    description=(
        "Создать сценарий с нуля или из шаблона (template_key) для любого типа задачи (social, mail, documents, general). "
        "Если base_prompt не передан, итоговый промпт автоматически собирается по названию, описанию и параметрам. "
        "Требует подтверждения владельца — сначала покажи понятное превью."
    ),
    confirm=True,
    required_permission="analysis.scenario.create",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Название сценария"},
            "task_type": {
                "type": "string",
                "enum": ["social", "mail", "documents", "general"],
                "description": "Группа задачи (social, mail, documents, general)",
            },
            "template_key": {
                "type": "string",
                "description": "Ключ шаблона из scenario_templates; поля шаблона можно переопределить",
            },
            "description": {"type": "string", "description": "Для каких задач подходит сценарий"},
            "include_media": {
                "type": "boolean",
                "description": "Анализировать ли изображения и видео (true) или только текст (false)",
            },
            "thinking_effort": {
                "type": "string",
                "enum": ["low", "medium", "high"],
                "description": "Глубина размышлений модели: low (быстрый), medium (сбалансированный), high (глубокий)",
            },
            "llm_model_id": {
                "type": "integer",
                "description": "ID одной выбранной модели из scenario_models (если не указан — подбирается лучшая)",
            },
            "content_types": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Совместимый список медиа (text, image, video); обычно задаётся через include_media",
            },
            "analysis_types": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Направления анализа (актуально для task_type=social)",
            },
            "scope": {
                "type": "object",
                "description": "Параметры анализа для social; если не заданы — генерируются по analysis_types",
            },
            "base_prompt": {
                "type": "string",
                "description": "Необязательный промпт; если пуст — формируется автоматически по настройкам",
            },
            "summary_prompt": {"type": "string", "description": "Промпт итоговой сводки (необязательно)"},
            "media_overrides": {"type": "object", "description": "Переопределения по медиа (необязательно)"},
        },
        "required": ["name"],
    },
)
async def scenario_create(
    name: str,
    task_type: Optional[str] = None,
    template_key: Optional[str] = None,
    description: Optional[str] = None,
    include_media: Optional[bool] = None,
    thinking_effort: Optional[str] = None,
    llm_model_id: Optional[int] = None,
    content_types: Optional[list[str]] = None,
    analysis_types: Optional[list[str]] = None,
    scope: Optional[dict[str, Any]] = None,
    base_prompt: Optional[str] = None,
    summary_prompt: Optional[str] = None,
    media_overrides: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    from app.integrations.catalog.crm_gate import ensure_task_type_creatable
    from app.services.ai.scenario import PlanLimitError, scenario_service
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.services.ai.scenario_prompt_composer import compose_scenario_prompt

    overrides: dict[str, Any] = {"name": name}
    for field, value in (
        ("task_type", task_type),
        ("description", description),
        ("include_media", include_media),
        ("thinking_effort", thinking_effort),
        ("llm_model_id", llm_model_id),
        ("content_types", content_types),
        ("analysis_types", analysis_types),
        ("scope", scope),
        ("base_prompt", base_prompt),
        ("summary_prompt", summary_prompt),
        ("media_overrides", media_overrides),
    ):
        if value is not None:
            overrides[field] = value

    try:
        if template_key:
            from app.services.ai.scenario_templates import expand_template_async

            tpl_overrides = {k: v for k, v in overrides.items() if k not in {"include_media", "llm_model_id"}}
            if include_media is not None:
                tpl_overrides["content_types"] = ScenarioBuilder.content_types_for_media(bool(include_media))
            draft = await expand_template_async(template_key, tpl_overrides)
            if llm_model_id is not None:
                draft.text_llm_model_id = llm_model_id
        else:
            draft = _draft_from_fields(overrides)
        ensure_task_type_creatable(draft.task_type, await _creatable_for_actor())
    except ValueError as e:
        return {"error": str(e)}

    if not draft.name.strip():
        return {"error": "Нужно название сценария"}

    eff_media = draft.include_media
    try:
        text_id, image_id, video_id, model_limitation = await _resolve_model_for_tool(
            include_media=eff_media,
            requested_model_id=draft.llm_model_id,
        )
    except ValueError as e:
        return {"error": str(e)}

    draft.text_llm_model_id = text_id
    draft.image_llm_model_id = image_id
    draft.video_llm_model_id = video_id
    draft.llm_strategy = ThinkingEffort(draft.thinking_effort).to_llm_strategy(eff_media)

    if not (draft.base_prompt or "").strip() or "{text}" not in (draft.base_prompt or ""):
        draft.base_prompt, _ = await compose_scenario_prompt(
            name=draft.name,
            description=draft.description,
            task_type=draft.task_type,
            user_prompt=draft.base_prompt,
            analysis_types=draft.analysis_types,
            include_media=eff_media,
            thinking_effort=draft.thinking_effort,
            selected_model_id=text_id,
        )

    from app.services.ai.scenario_schema import ScenarioSchemaError

    try:
        scenario = await scenario_service.create_scenario(
            name=draft.name,
            description=draft.description,
            task_type=draft.task_type,
            thinking_effort=draft.thinking_effort,
            analysis_types=draft.analysis_types,
            content_types=draft.content_types,
            scope=draft.scope,
            base_prompt=draft.base_prompt,
            media_overrides=draft.media_overrides,
            summary_prompt=draft.summary_prompt,
            is_default=False,
            max_tokens=None,
            llm_strategy=draft.llm_strategy,
            text_llm_model_id=draft.text_llm_model_id,
            image_llm_model_id=draft.image_llm_model_id,
            video_llm_model_id=draft.video_llm_model_id,
        )
    except (PlanLimitError, ScenarioSchemaError) as e:
        return {"error": str(e)}

    await _save_preferences(draft)
    return {
        "status": "created",
        "scenario": _brief(scenario),
        "model_limitation": model_limitation,
        "unknown_variables": _unknown_variables(draft),
        "warnings": _prompt_warnings(draft),
    }


@tool(
    name="scenario_update",
    description=(
        "Изменить поля сценария по id — частичное обновление (name, description, task_type, thinking_effort, "
        "include_media, llm_model_id, analysis_types, scope, base_prompt, is_active). Требует подтверждения владельца."
    ),
    confirm=True,
    required_permission="analysis.scenario.update",
    parameters={
        "type": "object",
        "properties": {
            "id": {"type": "integer", "description": "ID сценария"},
            "changes": {
                "type": "object",
                "description": (
                    "Поля для изменения: name, description, task_type, thinking_effort, include_media, "
                    "llm_model_id, content_types, analysis_types, scope, base_prompt, summary_prompt, "
                    "media_overrides, is_active"
                ),
            },
        },
        "required": ["id", "changes"],
    },
)
async def scenario_update(id: int, changes: dict[str, Any]) -> dict[str, Any]:
    from app.models import AgentScenario
    from app.services.ai.scenario_builder import ScenarioBuilder

    scenario = await AgentScenario.objects.get(id=int(id))
    if scenario is None:
        return {"error": f"Сценарий {id} не найден"}

    unknown = sorted(set(changes or {}) - set(WRITABLE_FIELDS))
    if unknown:
        return {"error": f"Нельзя изменить поля: {', '.join(unknown)}"}
    if not changes:
        return {"error": "Не передано ни одного поля для изменения"}

    try:
        checked = _validate(changes)
    except ValueError as e:
        return {"error": str(e)}

    if "task_type" in checked:
        current_tt = ScenarioTaskType.normalize(getattr(scenario, "task_type", None))
        if checked["task_type"] != current_tt:
            return {
                "error": (
                    "Тип задачи нельзя изменить после создания сценария. "
                    "Чтобы сменить тип задачи, создайте новый сценарий или дубликат."
                )
            }
        checked.pop("task_type", None)

    draft = ScenarioBuilder.draft_from_scenario(scenario)
    if "scope" in checked:
        merged = {**(scenario.scope or {})}
        for analysis_type, config in (checked.pop("scope") or {}).items():
            merged[analysis_type] = {**(merged.get(analysis_type) or {}), **config}
        try:
            _reject_targets_in_scope(merged)
        except ValueError as e:
            return {"error": str(e)}
        checked["scope"] = merged

    requested_model_id = checked.pop("llm_model_id", None)
    model_changed = (
        requested_model_id is not None
        or "include_media" in changes
        or "content_types" in checked
        or "text_llm_model_id" in checked
    )
    for field, value in checked.items():
        setattr(draft, field, value)

    if draft.task_type != "social":
        draft.analysis_types = []
        preserved = {}
        if isinstance(draft.scope, dict):
            for key in ("prompt_variables", "focus_options"):
                if key in draft.scope:
                    preserved[key] = draft.scope[key]
        draft.scope = preserved
    else:
        draft.scope = ScenarioBuilder.sanitize_scope(draft.scope or {}, draft.analysis_types or [])

    model_limitation = None
    if model_changed:
        target_model_id = (
            requested_model_id
            if requested_model_id is not None
            else (checked.get("text_llm_model_id") or draft.llm_model_id)
        )
        try:
            text_id, image_id, video_id, model_limitation = await _resolve_model_for_tool(
                include_media=draft.include_media,
                requested_model_id=target_model_id,
                wired_model_id=draft.llm_model_id,
            )
        except ValueError as e:
            return {"error": str(e)}
        draft.text_llm_model_id = text_id
        draft.image_llm_model_id = image_id
        draft.video_llm_model_id = video_id

    draft.llm_strategy = ThinkingEffort(draft.thinking_effort).to_llm_strategy(draft.include_media)
    unknown_vars = _unknown_variables(draft)

    from app.services.ai.scenario_schema import ScenarioSchemaError, validate_scenario_values

    try:
        validate_scenario_values(
            {"output_schema": scenario.output_schema, "analysis_types": draft.analysis_types, "scope": draft.scope}
        )
    except ScenarioSchemaError as error:
        return {"error": str(error)}

    await AgentScenario.objects.update_by_id(
        scenario.id,
        name=draft.name,
        description=draft.description,
        task_type=draft.task_type,
        thinking_effort=draft.thinking_effort,
        content_types=draft.content_types,
        analysis_types=draft.analysis_types,
        scope=draft.scope,
        base_prompt=draft.base_prompt,
        media_overrides=draft.media_overrides,
        summary_prompt=draft.summary_prompt,
        is_active=draft.is_active,
        llm_strategy=draft.llm_strategy,
        text_llm_model_id=draft.text_llm_model_id,
        image_llm_model_id=draft.image_llm_model_id,
        video_llm_model_id=draft.video_llm_model_id,
    )

    await _save_preferences(draft)
    stored = await AgentScenario.objects.get(id=scenario.id)
    return {
        "status": "updated",
        "scenario": _full(stored),
        "model_limitation": model_limitation,
        "unknown_variables": unknown_vars,
        "warnings": _prompt_warnings(draft),
    }


@tool(
    name="scenario_clone",
    description=(
        "Создать копию сценария по id под новым именем, при желании изменив часть полей в копии "
        "(task_type, thinking_effort, include_media, llm_model_id, description, base_prompt, analysis_types). "
        "Оригинал не меняется. Требует подтверждения владельца."
    ),
    confirm=True,
    required_permission="analysis.scenario.create",
    parameters={
        "type": "object",
        "properties": {
            "source_id": {"type": "integer", "description": "ID сценария-оригинала"},
            "new_name": {"type": "string", "description": "Название копии"},
            "changes": {
                "type": "object",
                "description": "Поля, которые нужно изменить только в копии",
            },
        },
        "required": ["source_id", "new_name"],
    },
)
async def scenario_clone(source_id: int, new_name: str, changes: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    from app.integrations.catalog.crm_gate import ensure_task_type_creatable
    from app.models import AgentScenario
    from app.services.ai.scenario import PlanLimitError, scenario_service
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.services.ai.scenario_prompt_composer import compose_scenario_prompt
    from app.services.ai.scenario_schema import ScenarioSchemaError

    source = await AgentScenario.objects.get(id=int(source_id))
    if source is None:
        return {"error": f"Сценарий {source_id} не найден"}

    unknown = sorted(set(changes or {}) - set(WRITABLE_FIELDS))
    if unknown:
        return {"error": f"Нельзя изменить поля: {', '.join(unknown)}"}

    draft = ScenarioBuilder.draft_from_scenario(source)
    try:
        checked = _validate(changes or {})
    except ValueError as e:
        return {"error": str(e)}

    requested_model_id = checked.pop("llm_model_id", None)
    for field, value in checked.items():
        setattr(draft, field, value)
    try:
        ensure_task_type_creatable(draft.task_type, await _creatable_for_actor())
    except ValueError as e:
        return {"error": str(e)}
    draft.name = new_name.strip()[:255]
    draft.is_default = False
    if draft.task_type != "social":
        draft.analysis_types = []
        preserved = {}
        if isinstance(draft.scope, dict):
            for key in ("prompt_variables", "focus_options"):
                if key in draft.scope:
                    preserved[key] = draft.scope[key]
        draft.scope = preserved
    else:
        draft.scope = ScenarioBuilder.sanitize_scope(draft.scope or {}, draft.analysis_types or [])

    model_limitation = None
    if requested_model_id is not None or (changes and ("include_media" in changes or "content_types" in checked)):
        try:
            text_id, image_id, video_id, model_limitation = await _resolve_model_for_tool(
                include_media=draft.include_media,
                requested_model_id=requested_model_id or draft.llm_model_id,
                wired_model_id=draft.llm_model_id,
            )
            draft.text_llm_model_id = text_id
            draft.image_llm_model_id = image_id
            draft.video_llm_model_id = video_id
        except ValueError as e:
            return {"error": str(e)}

    draft.llm_strategy = ThinkingEffort(draft.thinking_effort).to_llm_strategy(draft.include_media)
    if (
        changes
        and "base_prompt" not in changes
        and ("description" in changes or "task_type" in changes or "analysis_types" in changes)
    ):
        draft.base_prompt, _ = await compose_scenario_prompt(
            name=draft.name,
            description=draft.description,
            task_type=draft.task_type,
            user_prompt=None,
            analysis_types=draft.analysis_types,
            include_media=draft.include_media,
            thinking_effort=draft.thinking_effort,
            selected_model_id=draft.llm_model_id,
        )

    try:
        clone = await scenario_service.create_scenario(
            name=draft.name,
            description=draft.description,
            task_type=draft.task_type,
            thinking_effort=draft.thinking_effort,
            analysis_types=draft.analysis_types,
            content_types=draft.content_types,
            scope=draft.scope,
            base_prompt=draft.base_prompt,
            media_overrides=draft.media_overrides,
            summary_prompt=draft.summary_prompt,
            is_default=False,
            max_tokens=None,
            llm_strategy=draft.llm_strategy,
            text_llm_model_id=draft.text_llm_model_id,
            image_llm_model_id=draft.image_llm_model_id,
            video_llm_model_id=draft.video_llm_model_id,
            output_schema=deepcopy(source.output_schema),
        )
    except (PlanLimitError, ScenarioSchemaError) as e:
        return {"error": str(e)}

    return {
        "status": "cloned",
        "source_id": source.id,
        "scenario": _full(clone),
        "model_limitation": model_limitation,
        "unknown_variables": _unknown_variables(draft),
        "warnings": _prompt_warnings(draft),
    }


@tool(
    name="scenario_delete",
    description=(
        "Удалить сценарий по id. Активные связанные задачи будут приостановлены, а привязка к сценарию "
        "очищена (история и результаты сохраняются) — предупреди владельца, если сценарий используется. "
        "Требует подтверждения."
    ),
    confirm=True,
    required_permission="analysis.scenario.delete",
    parameters={
        "type": "object",
        "properties": {"id": {"type": "integer", "description": "ID сценария"}},
        "required": ["id"],
    },
)
async def scenario_delete(id: int) -> dict[str, Any]:
    from app.core.permissions import get_current_user
    from app.models import AgentScenario
    from app.services.ai.scenario import scenario_service

    scenario = await AgentScenario.objects.get(id=int(id))
    if scenario is None:
        return {"error": f"Сценарий {id} не найден"}

    actor = get_current_user()
    actor_id = getattr(actor, "id", None) if actor is not None else None
    result = await scenario_service.delete_scenario_safely(
        scenario.id,
        tenant_id=scenario.tenant_id,
        actor_user_id=actor_id if isinstance(actor_id, int) else None,
    )
    if not result.get("deleted"):
        return {"error": f"Не удалось удалить сценарий {id}"}
    return {
        "status": "deleted",
        "id": scenario.id,
        "name": scenario.name,
        "tasks_paused": result["total_paused"],
        "tasks_left_without_scenario": result["paused_tasks"] + result["detached_legacy_tasks"],
    }


@tool(
    name="scenario_sync_tasks",
    description=(
        "Синхронизировать актуальную версию сценария с выбранными (или всеми) активными каноническими задачами. "
        "Публикует новую ревизию vN+1 для доступных задач, пропуская задачи без прав или без доступа к модели. "
        "Требует подтверждения."
    ),
    confirm=True,
    required_permission="planner.task.update",
    parameters={
        "type": "object",
        "properties": {
            "scenario_id": {"type": "integer", "minimum": 1, "description": "ID сценария"},
            "task_ids": {
                "type": ["array", "null"],
                "items": {"type": "integer", "minimum": 1},
                "description": "Опциональный список ID задач (если не указан — все активные задачи со сценарием)",
            },
        },
        "required": ["scenario_id"],
    },
)
async def scenario_sync_tasks(scenario_id: int, task_ids: Optional[list[int]] = None) -> dict[str, Any]:
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.task_execution_plans import execution_plan_service

    try:
        return await execution_plan_service.sync_scenario_to_tasks(
            int(scenario_id),
            task_ids=task_ids,
            source="agent",
        )
    except PermissionError as err:
        return {"error": str(err)}
    except ExecutionPlanError as err:
        return {"error": str(err)}
