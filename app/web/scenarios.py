"""Scenarios `/scenarios` — single-page scenario designer, flat task-type groups, duplicate & active usage."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select

from app.models.analysis.agent_scenario import AgentScenario
from app.services.ai.scenario_schema import ScenarioSchemaError, validate_scenario_values
from app.types import ScenarioTaskType, ThinkingEffort

from .deps import add_flash, ensure_csrf, guard_web, perms_can, render

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/scenarios")


async def _scenario_usage_map(
    request: Request, *, only_scenario_id: int | None = None
) -> dict[int, list[dict[str, Any]]]:
    """Return active (non-closed) tasks linked to scenarios in this workspace."""
    tenant_id = getattr(request.state, "tenant_id", None)
    if tenant_id is None:
        return {}

    can_planner = perms_can(request, "plannertask", "view")
    can_legacy = perms_can(request, "agenttask", "view")
    if not (can_planner or can_legacy):
        return {}

    by_scenario: dict[int, list[dict[str, Any]]] = {}
    seen_titles: dict[int, set[str]] = {}

    if can_planner:
        from app.core.database import async_session_maker
        from app.core.pii import PIIError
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
                            plan, _ = _latest_definition(stored)
                        except (ExecutionPlanError, PIIError, ValueError, KeyError, TypeError):
                            continue
                        linked_ids = {int(step.scenario_id) for step in plan.steps if step.scenario_id is not None}
                        if only_scenario_id is not None:
                            if only_scenario_id not in linked_ids:
                                continue
                            linked_ids = {only_scenario_id}
                        title = (task_service.project(t).title or "").strip() or f"Задача #{t.id}"
                        for sid in linked_ids:
                            bucket = by_scenario.setdefault(sid, [])
                            bucket.append(
                                {
                                    "id": t.id,
                                    "name": title,
                                    "status_label": STATUS_LABELS.get(t.status, t.status),
                                    "href": f"/web/tasks/{t.id}",
                                }
                            )
                            seen_titles.setdefault(sid, set()).add(title.casefold())
        except Exception:  # noqa: BLE001 — usage block degrades to empty if task query fails
            logger.warning("Could not query canonical task usage for scenarios", exc_info=True)

    if can_legacy:
        from app.models import AgentTask

        qs = AgentTask.objects.filter(tenant_id=tenant_id, is_active=True)
        if only_scenario_id is not None:
            qs = qs.filter(agent_scenario_id=only_scenario_id)
        else:
            qs = qs.filter(agent_scenario_id__isnull=False)
        for legacy in await qs.order_by(AgentTask.name, AgentTask.id):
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
    """List scenarios grouped flatly by task type; active task counts only for permitted viewers."""
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.types import AnalysisType

    tenant_id = request.state.tenant_id
    can_view_tasks = perms_can(request, "plannertask", "view") or perms_can(request, "agenttask", "view")
    rows = await AgentScenario.objects.filter(tenant_id=tenant_id).order_by(AgentScenario.name, AgentScenario.id)
    usage_map = await _scenario_usage_map(request) if can_view_tasks else {}
    analysis_labels = {item.db_value: item.display_name for item in AnalysisType}

    grouped_items: dict[str, list[dict[str, Any]]] = {tt.value: [] for tt in ScenarioTaskType.ordered()}
    for r in rows:
        task_type = ScenarioTaskType.normalize(getattr(r, "task_type", None))
        effort = ThinkingEffort.normalize(
            getattr(r, "thinking_effort", None) or ThinkingEffort.from_llm_strategy(getattr(r, "llm_strategy", None))
        )
        media = set(ScenarioBuilder.media_types_for(list(r.content_types or [])))
        include_media = bool(media - {"text"}) if media else False
        active_tasks = usage_map.get(r.id, [])
        grouped_items[task_type].append(
            {
                "id": r.id,
                "name": r.name,
                "description": r.description or "",
                "task_type": task_type,
                "thinking_effort": effort,
                "thinking_effort_label": ThinkingEffort(effort).label,
                "is_active": r.is_active,
                "include_media": include_media,
                "media_label": "Текст и медиа" if include_media else "Только текст",
                "analysis_types": (
                    [analysis_labels.get(value, value) for value in (r.analysis_types or [])]
                    if task_type == "social"
                    else []
                ),
                "task_count": len(active_tasks) if can_view_tasks else None,
            }
        )

    scenario_groups = [
        {
            "key": tt.value,
            "label": tt.label,
            "description": tt.description,
            "count": len(grouped_items[tt.value]),
            "scenarios": grouped_items[tt.value],
        }
        for tt in ScenarioTaskType.ordered()
        if grouped_items[tt.value]
    ]
    return render(
        request,
        "web/scenarios.html",
        section="scenarios",
        scenario_groups=scenario_groups,
        has_scenarios=bool(rows),
        can_view_tasks=can_view_tasks,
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


@router.get("/new")
async def scenario_new(request: Request):
    """Start the single-page designer for a new scenario (media ON by default)."""
    denied = guard_web(request, "agentscenario", "create", back="/scenarios")
    if denied is not None:
        return denied

    from app.services.ai import scenario_prefs
    from app.services.ai.scenario_builder import ScenarioBuilder, ScenarioDraft

    actor = _request_memory_actor(request)
    draft = await scenario_prefs.apply_to_draft(
        ScenarioDraft(
            name="",
            task_type=ScenarioTaskType.SOCIAL.value,
            thinking_effort=ThinkingEffort.MEDIUM.value,
            is_active=True,
            content_types=ScenarioBuilder.content_types_for_media(True),
        ),
        actor_user_id=actor[0] if actor else None,
        is_owner=actor[1] if actor else False,
    )
    return await _editor_page(request, draft=draft, create=True)


@router.get("/{scenario_id}")
async def scenario_detail(request: Request, scenario_id: int):
    """Read + edit one saved scenario."""
    scenario = await _own_scenario(request, scenario_id)
    if scenario is None:
        add_flash(request, "error", "Сценарий не найден")
        return RedirectResponse("/scenarios", status_code=302)

    from app.services.ai.scenario_builder import ScenarioBuilder

    draft = ScenarioBuilder.draft_from_scenario(scenario)
    return await _editor_page(request, draft=draft, create=False, scenario_id=scenario.id)


@router.post("/{scenario_id}/duplicate")
async def scenario_duplicate(
    request: Request,
    scenario_id: int,
    token: str = Form("", alias="_csrf"),
):
    """Duplicate a saved scenario in the current workspace and open the copy."""
    from copy import deepcopy

    from app.services.ai.scenario import PlanLimitError, scenario_service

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

    copy_name = f"{(source.name or 'Сценарий')[:245]} (копия)"
    try:
        clone = await scenario_service.create_scenario(
            name=copy_name,
            description=source.description,
            task_type=getattr(source, "task_type", None) or ScenarioTaskType.SOCIAL.value,
            thinking_effort=getattr(source, "thinking_effort", None) or ThinkingEffort.MEDIUM.value,
            tenant_id=request.state.tenant_id,
            analysis_types=list(source.analysis_types or []),
            content_types=list(source.content_types or []),
            scope=deepcopy(source.scope or {}),
            base_prompt=source.base_prompt,
            media_overrides=deepcopy(source.media_overrides or {}),
            summary_prompt=source.summary_prompt,
            is_active=True,
            is_default=False,
            max_tokens=source.max_tokens,
            output_schema=deepcopy(source.output_schema),
            llm_strategy=source.llm_strategy,
            text_llm_model_id=source.text_llm_model_id,
            image_llm_model_id=source.image_llm_model_id,
            video_llm_model_id=source.video_llm_model_id,
        )
    except (PlanLimitError, ScenarioSchemaError) as exc:
        add_flash(request, "error", str(exc))
        return RedirectResponse(back, status_code=302)

    add_flash(request, "success", f"Создана копия сценария «{clone.name}»")
    return RedirectResponse(f"/scenarios/{clone.id}", status_code=302)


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
        draft, _note = _draft_from_form(await request.form())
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


def _draft_from_form(
    form,
    *,
    eligible_models: list[dict[str, Any]] | None = None,
) -> tuple["ScenarioDraft", str | None]:
    """Build a ScenarioDraft from the posted form and resolve single-model media capabilities."""
    from app.services.ai.scenario_builder import ScenarioBuilder, ScenarioDraft
    from app.services.ai.scenario_models import resolve_single_model_ids, select_models_for_scenario
    from app.types import AnalysisType

    def _getlist(key: str) -> list[str]:
        return form.getlist(key) if hasattr(form, "getlist") else (form.get(key) or [])

    raw_task_type = (form.get("task_type") or "").strip().lower()
    if raw_task_type and raw_task_type not in ScenarioTaskType.values():
        raise ValueError("Неизвестный тип задачи сценария")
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

    if task_type != "social":
        scope = {}
    elif not scope_raw:
        scope = ScenarioBuilder.build_scope_template(analysis_types)
    else:
        scope = ScenarioBuilder.sanitize_scope(scope_raw, analysis_types)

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


async def _editor_page(request: Request, *, draft, create: bool, scenario_id: int | None = None):
    """Render the single-page scenario editor with reactive model filtering & collapsible usage sidebar."""
    from app.core.analysis_constants import ANALYSIS_TYPE_DEFAULTS
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.services.ai.scenario_capabilities import social_analysis_catalog
    from app.services.ai.scenario_models import select_models_for_scenario
    from app.services.ai.scenario_prompt_composer import prompt_specs_for_ui
    from app.types import AnalysisType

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
    if not create and scenario_id is not None:
        usage_map = await _scenario_usage_map(request, only_scenario_id=scenario_id)
        active_tasks = usage_map.get(scenario_id, [])
        if active_tasks:
            usage = {
                "total": len(active_tasks),
                "tasks": active_tasks[:10],
            }

    return render(
        request,
        "web/scenario_wizard.html",
        section="scenarios",
        show_preview_step=perms is not None and perms.is_superuser_role,
        create=create,
        scenario_id=scenario_id,
        usage=usage,
        draft=draft,
        selected_model_id=initial_selected,
        task_types=[
            {"value": tt.value, "label": tt.label, "description": tt.description} for tt in ScenarioTaskType.ordered()
        ],
        thinking_efforts=[
            {"value": eff.value, "label": eff.label, "hint": eff.hint} for eff in ThinkingEffort.ordered()
        ],
        social_catalog=social_analysis_catalog(),
        prompt_specs=prompt_specs_for_ui(),
        llm_models=visible_models,
        model_selection=model_selection,
        available_variables=ScenarioBuilder.base_variables(),
        analysis_defaults=ANALYSIS_TYPE_DEFAULTS,
        all_analysis_types=[at.db_value for at in AnalysisType],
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
        draft, model_note = _draft_from_form(form, eligible_models=eligible_models)
    except ValueError as e:
        add_flash(request, "error", str(e))
        return RedirectResponse(back, status_code=302)

    if not draft.name.strip():
        add_flash(request, "error", "Введите название сценария")
        return RedirectResponse(back, status_code=302)

    raw_prompt = (draft.base_prompt or "").strip()
    composed_prompt, _used_llm = await compose_scenario_prompt(
        name=draft.name,
        description=draft.description,
        task_type=draft.task_type,
        user_prompt=raw_prompt,
        analysis_types=draft.analysis_types,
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

    if not raw_prompt or "{text}" not in raw_prompt:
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
    try:
        draft, model_note = _draft_from_form(form, eligible_models=eligible_models)
    except ValueError as e:
        add_flash(request, "error", str(e))
        return RedirectResponse(back, status_code=302)

    if not draft.name.strip():
        add_flash(request, "error", "Введите название сценария")
        return RedirectResponse(back, status_code=302)

    if draft.task_type == "social":
        draft.scope = ScenarioBuilder.sanitize_scope(
            {**(scenario.scope or {}), **draft.scope},
            draft.analysis_types,
        )
    else:
        draft.scope = {}

    raw_prompt = (draft.base_prompt or "").strip()
    composed_prompt, _used_llm = await compose_scenario_prompt(
        name=draft.name,
        description=draft.description,
        task_type=draft.task_type,
        user_prompt=raw_prompt,
        analysis_types=draft.analysis_types,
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
    if not raw_prompt or "{text}" not in raw_prompt:
        add_flash(request, "info", "Промпт для агента сформирован при сохранении")
    add_flash(request, "success", f"Сценарий «{draft.name}» сохранён")
    await _remember_preferences(request, scenario)
    return RedirectResponse(back, status_code=302)
