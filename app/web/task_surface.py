"""Unified task hub routes; domain changes stay in planner/calendar/task services."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Literal
from urllib.parse import urlencode
from uuid import UUID, uuid4

from fastapi import APIRouter, Form, HTTPException, Path, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import PositiveInt
from sqlalchemy.exc import SQLAlchemyError

from app.core.permissions import get_current_user, has_permission
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.types import ActionType
from app.web.deps import add_flash, csrf_token, ensure_csrf, perms_can, render, request_timezone

from .source_navigation import source_parent

router = APIRouter()


def _can(request: Request, resource: str) -> bool:
    return bool(has_permission(get_current_user(), resource, ActionType.VIEW))


def _form_checked(request: Request, form, *, repeated=()) -> None:
    """CSRF plus duplicate-field refusal for every hub mutation."""
    if not ensure_csrf(request, form.get("_csrf", "")) or any(
        len(form.getlist(key)) != 1 for key in form if key not in repeated
    ):
        raise HTTPException(403, "Invalid form")


def _wants_json(request: Request) -> bool:
    """The run modal asks for a receipt; a plain form keeps its redirect."""
    return (
        "application/json" in (request.headers.get("accept") or "")
        or (request.headers.get("x-requested-with") or "").lower() == "xmlhttprequest"
    )


# Admission-only context. Titles and recovery instructions are shared with
# terminal outcomes so a code has one meaning across the UI and notifications.
_RUN_ADMISSION_MESSAGES = {
    "reauth_required": "Сохранённая авторизация истекла, поэтому запуск не начат.",
    "payer_consent_required": "План задачи использует модель, а оплата не подтверждена.",
    "resource_unavailable": "Привязанный к сценарию источник больше не разрешается.",
    "plan_revision_unavailable": "Опубликованный план больше не совпадает с открытой страницей.",
    "task_closed": "Закрытая задача не принимает новые запуски.",
    "task_run_denied": "Владелец задачи не предоставил право запуска.",
    "task_view_denied": "Задача недоступна этому пользователю.",
    "retry_unavailable": "Предыдущий запуск уже начался или изменился.",
    "retry_requires_review": "У предыдущей попытки уже есть результат или контрольная точка.",
    "request_key_conflict": "Тот же запрос уже создан с другими параметрами.",
    "active_run": "Новый запуск не создан, чтобы не мешать текущему.",
    "invalid_form": "Не удалось подтвердить форму запуска.",
    "search_changed": "Поиск уже изменился. Проверьте последний запуск.",
    "search_blocked": "Лимит исчерпан или недоступен. Проверьте настройки поиска.",
}


_ACTIVATION_REASONS = {
    "activation_required": "Для запуска по условиям нужно отдельное подтверждение.",
    "activation_changed": "Задача изменилась. Проверьте актуальную версию и подтвердите запуск заново.",
    "approval_pending": "Ждём решения по предыдущей задаче.",
    "approval_denied": "Согласование отклонено. Эта ветка пропущена.",
    "branch_not_taken": "По результату решения выбрана другая ветка.",
    "prerequisite_pending": "Ждём завершения предыдущих задач.",
    "prerequisite_unavailable": "Проверьте доступ и версию результата предыдущей задачи.",
    "result_required": "Укажите конкретный результат предыдущей задачи.",
    "predecessor_failed": "Предыдущий запуск не завершён успешно. Проверьте его результат.",
    "predecessor_cancelled": "Предыдущая задача отменена.",
    "predecessor_partial": "Предыдущая задача выполнена частично. Нужен полный результат.",
    "task_paused": "Задача приостановлена.",
    "task_closed": "Задача закрыта.",
    "run_denied": "Нет права управлять запуском по условиям.",
    "plan_required": "Сначала сохраните настройки выполнения.",
    "task_authorization_lost": "Доступ изменился. Проверьте права и подключения.",
    "ready": "Условия выполнены. Запуск ждёт проверки планировщика.",
    "paused": "Ожидание приостановлено.",
    "cancelled": "Запуск отменён.",
    "done": "Запуск завершён.",
    "running": "Задача выполняется.",
    "pending": "Задача в очереди.",
    "failed": "Не удалось выполнить задачу. Проверьте историю запуска.",
    "unknown": "Результат требует проверки.",
    "payer_unavailable": "Проверьте доступ к оплате модели.",
    "source_busy": "Ждём освобождения источника.",
}
_ACTIVATION_ACTIONS = {
    "activate": "Включить запуск по условиям",
    "pause": "Приостановить ожидание",
    "retry": "Возобновить запуск по условиям",
    "cancel": "Отменить запуск по условиям",
}


def _activation_reason(reason):
    return _ACTIVATION_REASONS.get(reason) or _RUN_ADMISSION_MESSAGES.get(reason) or "Проверьте условия запуска."


def _error_code(error: Exception, fallback: str) -> str:
    """Only a short machine code leaves the server; free text stays internal."""
    raw = getattr(error, "code", None) or str(error)
    return raw if isinstance(raw, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", raw) else fallback


def _run_error(code: str, task_id: int, *, auth_provider: str | None = None) -> dict:
    from app.services.task_run_outcomes import CODE_MESSAGES, auth_reconnect

    title, hint = CODE_MESSAGES.get(code, ("Запуск не начат", "Обновите страницу и проверьте историю запусков."))
    payload = {
        "ok": False,
        "code": code,
        "title": title,
        "message": _RUN_ADMISSION_MESSAGES.get(code) or _ACTIVATION_REASONS.get(code, ""),
        "hint": hint,
        "task_url": f"/web/tasks/{task_id}",
    }
    payload.update(auth_reconnect(code, auth_provider) or {})
    return payload


def _is_embedded(request: Request, form=None) -> bool:
    if form is not None and form.get("embedded") == "1":
        return True
    return (getattr(request, "query_params", None) or {}).get("embedded") == "1"


def _form_values(form) -> dict:
    """Re-render submitted values without collapsing repeated fields.

    The wizard submits several `source_types` (and can submit several
    `source_ids`); `dict(form)` keeps only the last value, so a re-rendered step
    would silently drop the rest. The plan built from that form differs from the
    previewed one, and the confirmation token no longer matches.
    """
    if form is None:
        return {}
    if not hasattr(form, "getlist"):
        return dict(form)
    repeated_keys = {
        "source_ids",
        "source_types",
        "platforms",
        "collaborator_ids",
        "collection_content_types",
        "collection_engagement_types",
        "mail_connection_ids",
        "mail_grant_refs",
    }
    values: dict = {}
    for key in form.keys():
        items = form.getlist(key)
        values[key] = items if (key in repeated_keys or len(items) > 1) else items[0]
    return values


def _task_redirect(
    task_id: int,
    *,
    embedded: bool = False,
    edit: bool = False,
    saved: bool = False,
    close: bool = False,
    tab: str | None = None,
    setup_saved: bool = False,
    plan_event: bool = False,
) -> RedirectResponse:
    params: list[str] = []
    if embedded:
        params.append("embedded=1")
    if close and embedded:
        params.append("close=1")
    else:
        if edit:
            params.append("edit=1")
        if tab:
            params.append(f"tab={tab}")
        if saved and embedded:
            params.append("saved=1")
        if setup_saved:
            params.append("setup_saved=1")
        if plan_event:
            params.append("plan_event=1")
    query = f"?{'&'.join(params)}" if params else ""
    anchor = "#task-editor-summary" if edit and not close and embedded else ""
    return RedirectResponse(f"/web/tasks/{task_id}{query}{anchor}", status_code=303)


def _parse_collaborator_ids(form) -> list[int]:
    """Collaborator IDs exactly as submitted; a malformed value is refused, never dropped.

    Dropping a bad value would turn the submission into a smaller desired set and
    silently remove the collaborators the actor never unchecked.
    """
    values = form.getlist("collaborator_ids") if hasattr(form, "getlist") else []
    ids: list[int] = []
    for raw in values:
        text = str(raw or "").strip()
        if not re.fullmatch(r"[1-9]\d{0,9}", text):
            raise ValueError("invalid_collaborator")
        val = int(text)
        if val not in ids:
            ids.append(val)
    return ids


def _parse_grants(form, collaborator_ids):
    if "grants_present" not in form:
        return None
    grants = {}
    for uid in collaborator_ids:
        fields = (form.get(f"can_run_{uid}"), form.get(f"can_edit_queries_{uid}"))
        if any(value not in (None, "1") for value in fields):
            raise ValueError("invalid_collaborator")
        grants[uid] = fields[0] == "1", fields[1] == "1"
    return grants


def _deadline(due_date: str, due_time: str, timezone_name: str):
    """Date-only stays all-day; a time becomes an aware instant in the workspace zone."""
    from datetime import date, datetime
    from zoneinfo import ZoneInfo

    value_date = (due_date or "").strip()
    value_time = (due_time or "").strip()
    if not value_date:
        if value_time:
            raise ValueError("deadline_time_without_date")
        return None, None
    parsed_date = date.fromisoformat(value_date)
    if not value_time:
        return None, parsed_date
    parsed = datetime.strptime(value_time, "%H:%M")
    return datetime.combine(parsed_date, parsed.time(), tzinfo=ZoneInfo(timezone_name)), None


@router.post("/tasks/folders/{connection_id}/select")
async def task_folder_selection(request: Request, connection_id: int):
    from app.web.task_folder_picker import picker

    form = await request.form()
    _form_checked(request, form)
    return await picker(request, connection_id, form)


@router.get("/tasks/service-inputs", response_class=HTMLResponse)
async def task_service_choices(request: Request, task_kind: Literal["mail", "crm"]):
    """Refresh only the current editor step. A new connection is never selected by default."""
    from app.web.deps import templates
    from app.web.task_editor import connection_options
    from app.web.task_service_inputs import crm_choices

    if not (_can(request, "plannertask") and _can(request, "source") and perms_can(request, "plannertask", "update")):
        raise HTTPException(403, "Task inputs unavailable")
    try:
        if task_kind == "mail":
            operation, title = "messages.read_connected", "Почта и мессенджеры"
            choices = [row for row in await connection_options() if row["is_correspondence"]]
        else:
            operation, title = "crm.read", "Подключения CRM"
            choices = (await crm_choices())["crm_connections"]
    except (PermissionError, PlannerUnavailable):
        raise HTTPException(403, "Task inputs unavailable") from None
    accounts = templates.env.get_template("web/_task_service_inputs.html").module.accounts
    return HTMLResponse(
        accounts(operation, f"{task_kind}_connection_ids", title, choices, []),
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/tasks/eligible-sources")
async def task_source_choices(request: Request, task_kind: str = Query(min_length=1, max_length=32)):
    from app.services.task_source_eligibility import eligible_sources

    if not _can(request, "plannertask"):
        raise HTTPException(403, "Task source unavailable")
    try:
        return JSONResponse(await eligible_sources(task_kind), headers={"Cache-Control": "private, no-store"})
    except PermissionError:
        raise HTTPException(403, "Task source unavailable") from None
    except (ValueError, PlannerUnavailable):
        raise HTTPException(422, "Task source unavailable") from None


@router.get("/tasks")
async def task_hub(
    request: Request,
    scope: Literal["mine", "team"] = "mine",
    before_id: int | None = Query(None, gt=0),
    status: Literal["all", "open", "todo", "in_progress", "done", "cancelled"] = "open",
    priority: Literal["", "low", "medium", "high", "critical"] = "",
    filter: list[str] | None = Query(None),
    proposal_id: int | None = Query(None, gt=0, le=2**31 - 1),
    boundary: Literal["local_only", "company", "cloud"] = "cloud",
):
    """One list over the canonical task."""
    if not _can(request, "plannertask"):
        raise HTTPException(403, "Tasks unavailable")
    from app.services.workspace import task_hub as hub
    from app.tasks.cron import resolve_tz

    active_filters = [item.strip() for item in (filter or []) if isinstance(item, str) and item.strip()]
    if proposal_id is not None and (
        "decisions" not in active_filters or len(request.query_params.getlist("proposal_id")) != 1
    ):
        raise HTTPException(422, "Invalid proposal selection")
    list_kwargs: dict = {
        "scope": scope,
        "before_id": before_id,
        "status": status,
        "priority": priority or None,
    }
    if active_filters:
        list_kwargs["filters"] = active_filters
        list_kwargs["timezone_name"] = resolve_tz(getattr(request.state, "tenant", None))
    try:
        page = await hub.task_list(**list_kwargs)
    except PermissionError:
        raise HTTPException(403, "Tasks unavailable") from None
    except ValueError:
        raise HTTPException(422, "Invalid task query") from None
    proposals = None
    if "decisions" in active_filters:
        from app.web.actions import task_proposals

        proposals = await task_proposals(request, proposal_id)
        if isinstance(proposals, JSONResponse):
            return proposals
    decisions = await hub.pending_decisions(perms=getattr(request.state, "web_perms", None))
    tracker = {}
    if (
        scope == "mine"
        and status in {"all", "open"}
        and before_id is None
        and not priority
        and not active_filters
        and getattr(getattr(getattr(request, "app", None), "state", None), "task_provider_transport", None) is not None
    ):
        from app.web.tracker_tasks import list_context

        tracker = await list_context(request, status)
    service_ctx: dict = {}
    if (
        not page.get("items")
        and "decisions" not in active_filters
        and not (tracker and (tracker.get("page") or tracker.get("issue")))
    ):
        from app.web.section_services import section_service_context

        service_ctx = await section_service_context(request, "tasks")
    response = render(
        request,
        "web/task_hub.html",
        tracker=tracker,
        section="tasks",
        **service_ctx,
        page=page,
        active_filters=page.get("filters", active_filters),
        boundary=boundary,
        decisions=decisions,
        proposals=proposals,
        can_create=has_permission(get_current_user(), "plannertask", ActionType.CREATE),
        can_assist=await _can_assist(),
        run_key=uuid4().hex,
    )
    if proposals:
        response.headers["Cache-Control"] = "private, no-store"
    elif tracker:
        response.headers["Cache-Control"] = "private, no-store"
    return response


@router.post("/tasks/tracker")
async def tracker_action(request: Request):
    if not _can(request, "plannertask"):
        raise HTTPException(403, "Tasks unavailable")
    form = await request.form()
    _form_checked(request, form)
    from app.web.tracker_tasks import action

    response = await action(request, form)
    # A redirect can disclose a private task or issue ID through its Location header.
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def legacy_task_link(request, namespace, legacy_id, *, edit=False):
    """Resolve a historical ID without confusing it with a canonical task ID."""
    from app.core.tenant_context import current_tenant_id
    from app.services.planner.legacy_identity import project_legacy_task

    if not _can(request, "plannertask"):
        return None
    try:
        task = await project_legacy_task(current_tenant_id(), namespace, legacy_id)
    except (PlannerUnavailable, PermissionError):
        return None
    suffix = "?edit=1#task-editor-summary" if edit else ""
    if not edit and _is_embedded(request):
        suffix = "?embedded=1"
    return RedirectResponse(f"/web/tasks/{task.id}{suffix}", status_code=302)


async def _load_methodology_panel(request: Request, task_id: int, data: dict) -> tuple[dict | None, str]:
    """Build pinned methodology sidebar, drift state, and revision history for task detail/edit."""
    if not perms_can(request, "agentscenario", "view"):
        return None, "denied"
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.core.pii import PIIError, decrypt_pii
    from app.models import AgentScenario, TaskPlanRevision
    from app.models.planner import Task
    from app.services.planner.canonical_tasks import task_service as canonical_tasks
    from app.services.task_execution_plans import (
        _primary_scenario_id_from_plan_dict,
        detect_scenario_drift,
        execution_plan_service,
    )
    from app.services.workspace.task_hub import OPEN_STATUSES, STATUS_LABELS
    from app.types import ActionType

    async with async_session_maker() as session:
        identity = await canonical_tasks.action_actor(session, ActionType.VIEW)
        task_row = await canonical_tasks._task(session, task_id, identity)
        stored = await execution_plan_service._revision(session, task_row)
        if stored is None:
            task = data["task"]
            state = "unavailable" if task.get("has_scenario") or task.get("plan_values") else "unconfigured"
            return None, state
        try:
            raw_def = json.loads(decrypt_pii(stored.definition_encrypted))
        except (PIIError, ValueError, TypeError):
            return None, "unavailable"

        plan = raw_def.get("plan") if isinstance(raw_def, dict) else None
        steps = plan.get("steps") if isinstance(plan, dict) else None
        if not isinstance(steps, list) or not steps or any(not isinstance(step, dict) for step in steps):
            return None, "unavailable"
        scenario_id = _primary_scenario_id_from_plan_dict(plan)
        if not scenario_id or scenario_id < 0:
            has_scenario_ref = any(step.get("scenario_id") is not None for step in steps)
            if (
                not has_scenario_ref
                and int(stored.revision) > 1
                and any(step.get("operation") == "social.collect" for step in steps)
            ):
                data["instruction_history"] = {
                    "current_revision": int(stored.revision),
                    "history_scope": f"{identity[0]}:{identity[1]}:{task_id}",
                    "revisions": await execution_plan_service.list_revisions(
                        task_id, limit=20, include_comparison=True
                    ),
                }
            return None, "unavailable" if has_scenario_ref else "unconfigured"
        methodology = raw_def.get("methodology")
        snapshots = methodology.get("scenarios") if isinstance(methodology, dict) else None
        pinned_snap = snapshots.get(str(scenario_id)) if isinstance(snapshots, dict) else None
        if not isinstance(pinned_snap, dict) or not pinned_snap:
            return None, "unavailable"

        live_scenario = await session.scalar(
            select(AgentScenario).where(
                AgentScenario.tenant_id == task_row.tenant_id,
                AgentScenario.id == scenario_id,
            )
        )
        drift = detect_scenario_drift(raw_def, {scenario_id: live_scenario} if live_scenario is not None else {})

        other_linked_tasks: list[dict] = []
        can_update_scenario = perms_can(request, "agentscenario", "update")
        if can_update_scenario and live_scenario is not None and bool(live_scenario.is_active):
            can_update_tasks = perms_can(request, "plannertask", "update")
            if can_update_tasks:
                open_rows = list(
                    (
                        await session.scalars(
                            select(Task)
                            .where(
                                Task.tenant_id == identity[0],
                                canonical_tasks.visibility(identity[1], identity[2]),
                                Task.status.in_(OPEN_STATUSES),
                                Task.deleted_at.is_(None),
                                Task.id != task_id,
                            )
                            .order_by(Task.id)
                        )
                    ).all()
                )
                if open_rows:
                    other_ids = tuple(r.id for r in open_rows)
                    other_revs = list(
                        (
                            await session.scalars(
                                select(TaskPlanRevision)
                                .where(
                                    TaskPlanRevision.tenant_id == identity[0],
                                    TaskPlanRevision.task_id.in_(other_ids),
                                )
                                .order_by(TaskPlanRevision.task_id, TaskPlanRevision.revision.desc())
                            )
                        ).all()
                    )
                    latest_other: dict[int, TaskPlanRevision] = {}
                    for r in other_revs:
                        if r.task_id not in latest_other:
                            latest_other[r.task_id] = r
                    for other_row in open_rows:
                        rev_row = latest_other.get(other_row.id)
                        if rev_row is None:
                            continue
                        try:
                            other_def = json.loads(decrypt_pii(rev_row.definition_encrypted))
                        except (PIIError, ValueError, TypeError):
                            continue
                        if _primary_scenario_id_from_plan_dict(other_def.get("plan")) != scenario_id:
                            continue
                        if not await canonical_tasks._can_edit(session, other_row, identity):
                            continue
                        other_meta = (
                            other_def.get("revision_meta") if isinstance(other_def.get("revision_meta"), dict) else {}
                        )
                        other_linked_tasks.append(
                            {
                                "id": other_row.id,
                                "title": (canonical_tasks.project(other_row).title or "").strip()
                                or f"Задача #{other_row.id}",
                                "status_label": STATUS_LABELS.get(other_row.status, other_row.status),
                                "is_task_override": bool(
                                    other_meta.get("is_task_override") or other_meta.get("source") == "task_override"
                                ),
                            }
                        )

    revisions = await execution_plan_service.list_revisions(task_id, limit=20, include_comparison=True)
    scenario_updated_at = getattr(live_scenario, "updated_at", None)
    scenario_edit_stamp = "missing" if live_scenario is None else ""
    if scenario_updated_at is not None:
        live_fingerprint = (drift or {}).get("live_fingerprint", "") or "inactive"
        scenario_edit_stamp = f"{scenario_id}:{scenario_updated_at}:{live_fingerprint}"

    return {
        "scenario_id": scenario_id,
        "scenario_name": str(pinned_snap.get("name") or (live_scenario.name if live_scenario else "") or ""),
        "scenario_exists": live_scenario is not None,
        "scenario_is_active": bool(live_scenario and live_scenario.is_active),
        "current_revision": int(stored.revision),
        "history_scope": f"{identity[0]}:{identity[1]}:{task_id}",
        "scenario_edit_stamp": scenario_edit_stamp,
        "is_task_override": bool(drift and drift.get("is_task_override")),
        "drift": drift,
        **await _instruction_fields(request, pinned_snap),
        "revisions": revisions,
        "can_update_scenario": can_update_scenario and bool(live_scenario and live_scenario.is_active),
        "can_create_scenario": perms_can(request, "agentscenario", "create"),
        "other_linked_tasks": other_linked_tasks,
    }, "ready"


async def _instruction_fields(request, pinned_snap):
    from app.core.analysis_constants import BUSINESS_TOPIC_PRESETS
    from app.models import AgentScenario
    from app.services.ai.grant_metadata_cache import call_health
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.services.ai.scenario_capabilities import social_analysis_catalog, task_type_focus_catalog
    from app.services.ai.scenario_models import select_models_for_scenario
    from app.types import ScenarioTaskType, ThinkingEffort
    from app.web.account_limits import picker_limits
    from app.web.scenarios import (
        INTENT_PRESETS,
        SENTIMENT_PRESETS,
        TOXICITY_LEVELS,
        _extract_visual_scope,
        _load_models_for_request,
    )

    transient_sc = AgentScenario(
        name=str(pinned_snap.get("name") or ""),
        task_type=ScenarioTaskType.normalize(pinned_snap.get("task_type")),
        thinking_effort=ThinkingEffort.normalize(
            pinned_snap.get("thinking_effort") or ThinkingEffort.from_llm_strategy(pinned_snap.get("llm_strategy"))
        ),
        content_types=list(pinned_snap.get("content_types") or []),
        analysis_types=list(pinned_snap.get("analysis_types") or []),
        scope=dict(pinned_snap.get("scope") or {}),
        base_prompt=pinned_snap.get("base_prompt"),
        media_overrides=dict(pinned_snap.get("media_overrides") or {}),
        summary_prompt=pinned_snap.get("summary_prompt"),
        max_tokens=pinned_snap.get("max_tokens"),
        text_llm_model_id=pinned_snap.get("text_llm_model_id"),
        image_llm_model_id=pinned_snap.get("image_llm_model_id"),
        video_llm_model_id=pinned_snap.get("video_llm_model_id"),
        llm_strategy=pinned_snap.get("llm_strategy"),
    )
    draft = ScenarioBuilder.draft_from_scenario(transient_sc)
    all_models = await _load_models_for_request(request, wired_model_id=draft.llm_model_id)
    model_selection = select_models_for_scenario(
        all_models,
        include_media=draft.include_media,
        selected_model_id=draft.llm_model_id,
    )
    thinking_efforts = [{"value": eff.value, "label": eff.label, "hint": eff.hint} for eff in ThinkingEffort.ordered()]
    return {
        "draft": draft,
        "selected_model_id": draft.llm_model_id,
        "model_limits": await picker_limits(request, model_selection["models"]),
        "models": [
            {
                **model,
                "analyze": model.get("capabilities", []),
                "call_health": call_health(model.get("use_count"), model.get("fail_count")),
            }
            for model in model_selection["models"]
        ],
        "model_limitation_note": model_selection.get("limitation_note") or "",
        "thinking_efforts": thinking_efforts,
        "social_catalog": social_analysis_catalog(),
        "focus_catalog": task_type_focus_catalog(),
        "visual_scope": _extract_visual_scope(draft.scope),
        "visual_scope_meta": {
            "sentiment": list(SENTIMENT_PRESETS),
            "businessTopics": list(BUSINESS_TOPIC_PRESETS),
            "toxicityLevels": list(TOXICITY_LEVELS),
            "intents": list(INTENT_PRESETS),
        },
    }


@router.get("/tasks/{task_id:int}/instruction-template")
async def instruction_template(
    request: Request, task_id: int = Path(gt=0), scenario_id: int | None = Query(None, gt=0)
):
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.task_execution_plans import execution_plan_service

    if not perms_can(request, "agentscenario", "view") or not perms_can(request, "plannertask", "update"):
        raise HTTPException(403, "Task update denied")
    try:
        preview = await execution_plan_service.preview_instruction_template(task_id, scenario_id=scenario_id)
    except (PermissionError, PlannerUnavailable, PlannerConflict, ValueError, ExecutionPlanError):
        raise HTTPException(409, "Template unavailable") from None
    snapshot = preview["methodology"] or {}
    panel = {
        **(
            await _instruction_fields(request, snapshot)
            if snapshot
            else {"draft": {}, "visual_scope": {}, "visual_scope_meta": {}}
        ),
        "scenario_id": scenario_id,
        "scenario_name": snapshot.get("name", ""),
        "current_revision": preview["revision"],
        "template_signature": preview["template_signature"],
        "revisions": [],
    }
    embedded = request.query_params.get("embedded") == "1"
    response = render(
        request,
        "web/_task_methodology_sidebar.html",
        methodology_panel=panel,
        task={"id": task_id, "version": preview["task_version"]},
        editable=True,
        embedded_editor=embedded,
        _emb_q="?embedded=1" if embedded else "",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


async def _render_card(request, task_id, *, form=None, error=None, step=None, status=200):
    """Re-read task rights and current version before showing a submitted draft."""
    from app.services.workspace import task_hub as hub
    from app.web.task_editor import editor_options

    try:
        data = await hub.card(task_id, perms=getattr(request.state, "web_perms", None))
    except PermissionError:
        raise HTTPException(403, "Task unavailable") from None
    except (PlannerUnavailable, ValueError):
        raise HTTPException(404, "Task unavailable") from None
    from app.web.digests import task_digest_link

    query_params = getattr(request, "query_params", {}) or {}
    is_editable = any(action["reference"] == "edit" for action in data["actions"]["actions"])
    automation = (
        await editor_options() if is_editable else {"platforms": {}, "source_types": {}, "sources": [], "scenarios": []}
    )
    methodology_panel, methodology_state = await _load_methodology_panel(request, task_id, data)
    from app.services.calendar.task_events import continuation

    event_context = None
    if is_editable and data["task"].get("version"):
        event_context = continuation(
            getattr(request.state, "tenant_id", None),
            getattr(get_current_user(), "id", None),
            task_id,
            data["task"]["version"],
        )
    return render(
        request,
        "web/task_hub_detail.html",
        digest_link=await task_digest_link(task_id),
        section="tasks",
        status_code=status,
        form_values=_form_values(form),
        form_error=error,
        edit_step=step,
        embedded_editor=query_params.get("embedded") == "1",
        setup_saved=query_params.get("setup_saved") == "1",
        automation=automation,
        methodology_panel=methodology_panel,
        methodology_state=methodology_state,
        activation_reason=_activation_reason,
        activation_actions=_ACTIVATION_ACTIONS,
        event_context=event_context,
        plan_event=query_params.get("plan_event") == "1",
        members=(await hub.members() if data["task"].get("can_share") and is_editable else []),
        run_key=uuid4().hex,
        can_manage=hub.can_manage_tasks(),
        **data,
    )


def _calendar_connectors(request, *, hidden: frozenset[str], for_write=False):
    """Offer only configured sign-ins that can grant the requested access."""
    from app.integrations.catalog.task_capabilities import connector_product_capabilities
    from app.services.connections.provider_oauth import yandex_calendar_oauth_configured, yandex_calendar_write_enabled
    from app.services.tenancy.entitlements import decide
    from app.web.source_connect import google_calendar_oauth_configured

    if not perms_can(request, "plannertask", "create"):
        return []
    tenant = getattr(request.state, "tenant", None)
    configured = (
        ("google_calendar", google_calendar_oauth_configured()),
        ("yandex_calendar", yandex_calendar_oauth_configured() and (not for_write or yandex_calendar_write_enabled())),
    )
    result = []
    for provider, ready in configured:
        if provider in hidden:
            continue
        required = connector_product_capabilities(provider)
        if ready and (not required or decide(tenant, required).allowed):
            result.append(provider)
    return result


@router.post("/tasks/{task_id}/event/{operation}")
async def task_event(
    request: Request,
    operation: Literal["destinations", "preview", "confirm"],
    task_id: int = Path(gt=0),
    expected_version: int = Form(gt=0),
    context: str = Form(max_length=512),
):
    from app.services.calendar.contracts import CalendarError
    from app.services.calendar.service import calendar_service
    from app.services.calendar.task_events import TaskEvent, destinations, preview_task_event
    from app.services.commands.ledger import CommandError

    form = await request.form()
    _form_checked(request, form)
    try:
        if operation == "destinations":
            result = await destinations(task_id, expected_version, context, inspect_link=True)
            if "choices" in result:
                from app.services.connections.visibility import hidden_for_user

                result["connectors"] = _calendar_connectors(
                    request, for_write=True, hidden=await hidden_for_user(request.state.web_user)
                )
        elif "change" in form or "event_id" in form:
            from app.services.calendar.task_changes import ChangeRequest, preview_task_change

            change = ChangeRequest(
                task_id=task_id,
                expected_version=expected_version,
                connection_id=int(form.get("connection_id", "")),
                event_id=int(form.get("event_id", "")),
                change=form.get("change"),
                title=form.get("title"),
                start=form.get("start"),
                end=form.get("end"),
                timezone=form.get("timezone"),
            )
            if operation == "preview":
                result = await preview_task_change(calendar_service, change, context)
            else:
                if form.get("confirm") != "yes" or not form.get("confirmation"):
                    raise HTTPException(422, "Подтвердите изменение события")
                result = await calendar_service.execute(
                    None, task_event=change, context=context, confirmation=form["confirmation"]
                )
        else:
            event = TaskEvent(
                task_id=task_id,
                expected_version=expected_version,
                connection_id=int(form.get("connection_id", "")),
                start=form.get("start", ""),
                end=form.get("end", ""),
                timezone=form.get("timezone", ""),
            )
            if operation == "preview":
                result = await preview_task_event(calendar_service, event, context)
            else:
                if form.get("confirm") != "yes" or not form.get("confirmation"):
                    raise HTTPException(422, "Подтвердите отправку события")
                result = await calendar_service.execute(
                    None, task_event=event, context=context, confirmation=form["confirmation"]
                )
    except (CommandError, PermissionError, PlannerUnavailable):
        raise HTTPException(403, "Нет доступа к задаче или записи в календарь.") from None
    except PlannerConflict:
        raise HTTPException(409, "Данные изменились или событие уже связано. Обновите задачу.") from None
    except (ValueError, TypeError):
        raise HTTPException(422, "Проверьте календарь, часовой пояс и время начала и окончания.") from None
    except (CalendarError, OSError):
        raise HTTPException(503, "Проверьте подключение календаря. Задача сохранена.") from None
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/tasks/{task_id}/queries")
async def update_task_queries(request: Request, task_id: int = Path(gt=0)):
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.task_query_edit import QueryEdit, edit_queries

    form = await request.form()
    _form_checked(request, form)
    try:
        change = QueryEdit(
            expected_version=int(form.get("expected_version", "")),
            step=form.get("step", ""),
            queries=form.get("queries", "").splitlines(),
        )
        await edit_queries(task_id, change)
    except PermissionError:
        raise HTTPException(403, "Нет права изменять запросы") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Задача недоступна") from None
    except PlannerConflict:
        raise HTTPException(409, "Обновите карточку задачи") from None
    except (ValueError, ExecutionPlanError):
        raise HTTPException(422, "Проверьте поисковые запросы") from None
    return _task_redirect(task_id, embedded=_is_embedded(request, form), saved=True)


@router.post("/tasks/{task_id}/edit")
async def task_hub_edit(
    request: Request,
    task_id: int = Path(gt=0),
    title: str = Form(""),
    description: str = Form(""),
    expected_version: int = Form(...),
    priority: str = Form("medium"),
    visibility: str = Form("private"),
    assignee_id: str = Form(""),
    status: str = Form(""),
    due_date: str = Form(""),
    due_time: str = Form(""),
    embedded: str = Form(""),
    return_to: str = Form(""),
):
    form = await request.form()
    _form_checked(
        request,
        form,
        repeated=(
            "collaborator_ids",
            "disk_key",
            "source_ids",
            "source_types",
            "platforms",
            "collection_content_types",
            "collection_engagement_types",
            "crm_connection_ids",
            "mail_connection_ids",
            "mail_grant_refs",
        ),
    )
    from app.core.database import async_session_maker
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.planner.canonical_tasks import UpdateTask
    from app.services.planner.canonical_tasks import task_service as canonical_tasks
    from app.services.workspace import task_hub as hub
    from app.web.task_editor import save_inline_plan_if_changed

    try:
        sharing = {}
        if "visibility" in form:
            sharing["visibility"] = visibility
        if "assignee_id" in form:
            sharing["assignee_id"] = int(assignee_id) if assignee_id.strip() else None
        collaborator_ids = _parse_collaborator_ids(form)
        if collaborator_ids and sharing.get("visibility") == "private":
            raise ValueError("collaborators_require_shared_visibility")
        change = UpdateTask(
            expected_version=expected_version,
            scope="occurrence",
            title=title,
            **({"description": description} if "description" in form else {}),
            **({"priority": priority} if "priority" in form else {}),
            **sharing,
        )
        # One transaction: basic fields, deadline, collaborators and the inline
        # plan either all land or none does; a rejected step leaves no partial edit.
        async with async_session_maker() as session, session.begin():
            updated = await canonical_tasks.update(task_id, change, session=session)
            version = updated.version
            if "due_date" in form or "due_time" in form:
                due_at, due_day = _deadline(due_date, due_time, updated.timezone)
                if (
                    due_at
                    and updated.due_at
                    and updated.due_at.astimezone(due_at.tzinfo).strftime("%Y-%m-%d %H:%M") == f"{due_date} {due_time}"
                ):
                    due_at = updated.due_at
                rescheduled = await hub.reschedule(
                    task_id,
                    expected_version=version,
                    due_at=due_at,
                    due_date=due_day,
                    timezone_name=updated.timezone,
                    session=session,
                )
                if getattr(rescheduled, "version", None):
                    version = rescheduled.version
            if "collaborators_present" in form or "collaborator_ids" in form:
                version = await hub.sync_collaborators(
                    task_id,
                    collaborator_ids,
                    grants=_parse_grants(form, collaborator_ids),
                    expected_version=version,
                    session=session,
                )
            if form.get("has_inline_plan") == "1":
                await save_inline_plan_if_changed(session, task_id, form, browser_session=request.session)
    except PermissionError:
        raise HTTPException(403, "Task update denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except PlannerConflict:
        return await _render_card(
            request,
            task_id,
            form=form,
            error="Задача изменилась. Сверьте данные перед повторным сохранением.",
            step="main",
            status=409,
        )
    except (ValueError, ExecutionPlanError) as err:
        msg = _editor_error(err, fallback="Проверьте название, дату и параметры задачи.")
        return await _render_card(request, task_id, form=form, error=msg, step="main", status=422)
    add_flash(request, "success", "✓ Изменения сохранены.")
    is_embedded = _is_embedded(request, form)
    if return_to and return_to.startswith("/web/tasks"):
        return RedirectResponse(return_to, status_code=303)
    return _task_redirect(
        task_id,
        embedded=is_embedded,
        edit=True,
        saved=True,
        close=form.get("close_after_save") == "1",
    )


@router.post("/tasks/{task_id}/field")
async def task_hub_quick_field(
    request: Request,
    task_id: int = Path(gt=0),
    field: Literal["status", "priority", "visibility"] = Form(...),
    value: str = Form(...),
    expected_version: int = Form(..., gt=0),
):
    form = await request.form()
    _form_checked(request, form)
    from app.services.planner.canonical_tasks import UpdateTask
    from app.services.planner.canonical_tasks import task_service as canonical_tasks
    from app.services.workspace.task_hub import PRIORITY_LABELS, STATUS_LABELS, VISIBILITY_LABELS

    allowed = {
        "status": STATUS_LABELS,
        "priority": PRIORITY_LABELS,
        "visibility": VISIBILITY_LABELS,
    }
    if field == "status":
        return JSONResponse({"error": "Недопустимый статус для быстрого переключения."}, status_code=422)
    if value not in allowed[field]:
        return JSONResponse({"error": "Недопустимое значение."}, status_code=422)
    try:
        updated = await canonical_tasks.update(
            task_id,
            UpdateTask(expected_version=expected_version, scope="occurrence", **{field: value}),
        )
    except PermissionError:
        return JSONResponse({"error": "Недостаточно прав для изменения поля."}, status_code=403)
    except PlannerUnavailable:
        return JSONResponse({"error": "Задача не найдена."}, status_code=404)
    except PlannerConflict:
        return JSONResponse({"error": "Задача была изменена; обновите карточку."}, status_code=409)
    except ValueError:
        return JSONResponse({"error": "Некорректное значение."}, status_code=422)
    return JSONResponse(
        {
            "ok": True,
            "version": updated.version,
            "field": field,
            "value": value,
            "label": allowed[field][value],
        }
    )


@router.post("/tasks/{task_id}/pause")
async def task_hub_pause(
    request: Request,
    task_id: int = Path(gt=0),
    expected_version: int = Form(..., gt=0),
    comment: str = Form(""),
    pause_schedule: str = Form("yes"),
):
    form = await request.form()
    _form_checked(request, form)
    from app.services.workspace import task_hub as hub

    try:
        await hub.pause_task(
            task_id,
            expected_version=expected_version,
            comment=comment,
            pause_schedule=(pause_schedule == "yes"),
        )
    except PermissionError:
        raise HTTPException(403, "Task pause denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except PlannerConflict:
        return await _render_card(
            request,
            task_id,
            form=form,
            error="Задача изменилась. Обновите карточку перед приостановкой.",
            step="manage",
            status=409,
        )
    except ValueError:
        return await _render_card(
            request,
            task_id,
            form=form,
            error="Укажите комментарий для приостановки задачи.",
            step="manage",
            status=422,
        )
    add_flash(request, "success", "Задача приостановлена.")
    return _task_redirect(task_id, embedded=_is_embedded(request, form), tab="manage", saved=True)


@router.post("/tasks/{task_id}/deadline")
async def task_hub_deadline(
    request: Request,
    task_id: int = Path(gt=0),
    expected_version: int = Form(...),
    due_date: str = Form(""),
    due_time: str = Form(""),
):
    form = await request.form()
    _form_checked(request, form)
    from app.services.planner.canonical_tasks import task_service
    from app.services.workspace import task_hub as hub

    try:
        task = await task_service.get(task_id)
        due_at, due_day = _deadline(due_date, due_time, task.timezone)
        # A repeated local minute can identify the second DST occurrence. Keep
        # the stored instant (including seconds) when its displayed value is unchanged.
        if (
            due_at
            and task.due_at
            and task.due_at.astimezone(due_at.tzinfo).strftime("%Y-%m-%d %H:%M") == f"{due_date} {due_time}"
        ):
            due_at = task.due_at
        await hub.reschedule(
            task_id, expected_version=expected_version, due_at=due_at, due_date=due_day, timezone_name=task.timezone
        )
    except PermissionError:
        raise HTTPException(403, "Task update denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except PlannerConflict:
        return await _render_card(
            request,
            task_id,
            form=form,
            error="Задача изменилась. Сверьте срок перед повторным сохранением.",
            step="timing",
            status=409,
        )
    except ValueError:
        return await _render_card(
            request, task_id, form=form, error="Проверьте дату и время срока.", step="timing", status=422
        )
    add_flash(request, "success", "Срок обновлён. Запуск не начат.")
    return _task_redirect(task_id, embedded=_is_embedded(request, form), saved=True)


@router.post("/tasks/{task_id}/search-batch")
async def search_batch_action(
    request: Request,
    task_id: int = Path(gt=0),
    revision: int = Form(gt=0),
    parent: int = Form(ge=0),
    command: str = Form(),
):
    from app.services.task_search_batches import SEARCH_COUNTERS, action

    form = await request.form()
    _form_checked(request, form)
    if str(request.state.tenant_id) != form.get("workspace") or str(get_current_user().id) != form.get("actor"):
        raise HTTPException(409, "Context changed")
    try:
        options = {key: int(form[key]) for key in (*SEARCH_COUNTERS, "daily") if form.get(key)}
        run = await action(task_id, revision, parent, command, {**options, "automatic": form.get("automatic") == "on"})
    except (PermissionError, PlannerUnavailable):
        raise HTTPException(403, "Search unavailable") from None
    except ValueError as error:
        if _wants_json(request):
            return JSONResponse(_run_error(_error_code(error, "search_changed"), task_id), status_code=409)
        add_flash(request, "error", "Действие недоступно. Обновите карточку и проверьте состояние поиска.")
    else:
        if _wants_json(request) and run is not None:
            return _run_admitted(task_id, run)
        if command == "options":
            if _wants_json(request):
                return JSONResponse({"ok": True})
            add_flash(request, "success", "Настройки поиска сохранены.")
            query = "embedded=1&" if _is_embedded(request, form) else ""
            return RedirectResponse(f"/web/tasks/{task_id}?{query}edit=1#task-search-options", status_code=303)
        if command == "skip":
            add_flash(request, "success", "Остаток периода пропущен. Собранные записи сохранены.")
        elif command == "continue":
            add_flash(request, "success", "Продолжение поиска принято.")
    query = "embedded=1&" if _is_embedded(request, form) else ""
    return RedirectResponse(f"/web/tasks/{task_id}?{query}tab=manage#task-management-runs", status_code=303)


def _run_admitted(task_id, run):
    return JSONResponse(
        {
            "ok": True,
            "run_id": run.run_id,
            "job_id": run.job_id,
            "status": run.status,
            "replayed": run.replayed,
            "title": f"Запуск №{run.run_id}",
            "status_url": f"/web/tasks/{task_id}/runs/{run.run_id}/status",
            "cancel_url": f"/web/tasks/{task_id}/runs/{run.run_id}/cancel",
            "can_cancel": run.status in {"pending", "running"},
            "task_url": f"/web/tasks/{task_id}",
        }
    )


@router.post("/tasks/{task_id}/run")
async def task_hub_run(
    request: Request,
    task_id: int = Path(gt=0),
    expected_revision: int = Form(..., gt=0),
    request_key: str = Form(..., min_length=1, max_length=128),
    replace_run_id: int | None = Form(None, gt=0),
):
    form = await request.form()
    try:
        _form_checked(request, form)
    except HTTPException:
        if _wants_json(request):
            return JSONResponse(_run_error("invalid_form", task_id), status_code=403)
        raise
    from app.services.task_run_admission import TaskRunAdmissionError, task_run_service

    try:
        run = await task_run_service.admit_manual(
            task_id, expected_revision=expected_revision, request_key=request_key, replace_run_id=replace_run_id
        )
    except PermissionError as error:
        if _wants_json(request):
            return JSONResponse(_run_error(_error_code(error, "task_run_denied"), task_id), status_code=403)
        raise HTTPException(403, "Run denied") from None
    except PlannerUnavailable:
        if _wants_json(request):
            return JSONResponse(_run_error("task_unavailable", task_id), status_code=404)
        raise HTTPException(404, "Task unavailable") from None
    except (PlannerConflict, TaskRunAdmissionError, ValueError) as error:
        code = _error_code(error, "run_unavailable")
        if _wants_json(request):
            return JSONResponse(
                _run_error(code, task_id, auth_provider=getattr(error, "auth_provider", None)), status_code=409
            )
        failure = _run_error(code, task_id)
        add_flash(
            request, "error", " ".join(part for part in (failure["title"], failure["message"], failure["hint"]) if part)
        )
        return _task_redirect(task_id, embedded=_is_embedded(request, form))
    if _wants_json(request):
        return _run_admitted(task_id, run)
    add_flash(request, "success", f"Запуск №{getattr(run, 'run_id', '')} принят")
    return _task_redirect(task_id, embedded=_is_embedded(request, form), saved=True)


@router.post("/tasks/{task_id}/complete")
async def task_hub_complete(request: Request, task_id: int = Path(gt=0), expected_version: int = Form(...)):
    form = await request.form()
    _form_checked(request, form)
    from app.services.planner.canonical_tasks import task_service as canonical_tasks

    try:
        await canonical_tasks.complete(task_id, expected_version)
    except PermissionError:
        raise HTTPException(403, "Task update denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except (PlannerConflict, ValueError):
        raise HTTPException(409, "Task changed; reload before completing") from None
    add_flash(request, "success", "✓ Задача закрыта")
    return _task_redirect(task_id, embedded=_is_embedded(request, form), saved=True)


@router.post("/tasks/{task_id}/reopen")
async def task_hub_reopen(request: Request, task_id: int = Path(gt=0), expected_version: int = Form(...)):
    form = await request.form()
    _form_checked(request, form)
    from app.services.planner.canonical_tasks import task_service as canonical_tasks

    tenant_obj = getattr(getattr(request, "state", None), "tenant", None)
    tz_name = (
        getattr(tenant_obj, "timezone", None)
        or getattr(getattr(request, "state", None), "_tenant_tz", None)
        or "Europe/Moscow"
    )
    try:
        await canonical_tasks.reopen(task_id, expected_version, tz_name=tz_name)
    except PermissionError:
        raise HTTPException(403, "Task update denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except (PlannerConflict, ValueError):
        raise HTTPException(409, "Task cannot be reopened; reload before retrying") from None
    add_flash(request, "success", "Задача снова открыта")
    return _task_redirect(task_id, embedded=_is_embedded(request, form), saved=True)


def _confirm_page(request, task_id, kind, heading, description, lines, action, confirmation, submit, **extra):
    embedded_editor = bool(extra.pop("embedded_editor", False) or _is_embedded(request))
    return render(
        request,
        "web/task_hub_confirm.html",
        section="tasks",
        task_id=task_id,
        kind=kind,
        heading=heading,
        description=description,
        lines=lines,
        action=action,
        confirmation=confirmation,
        submit=submit,
        embedded_editor=embedded_editor,
        **extra,
    )


@router.post("/tasks/{task_id}/activation/{operation}/preview")
async def task_activation_preview(
    request: Request, operation: Literal["activate", "pause", "retry", "cancel"], task_id: int = Path(gt=0)
):
    from app.services.task_run_prerequisites import activation_service

    form = await request.form()
    _form_checked(request, form)
    try:
        preview = await activation_service.preview(task_id, operation)
    except (PermissionError, PlannerUnavailable):
        raise HTTPException(403, "Нет доступа к запуску") from None
    except (PlannerConflict, ValueError):
        raise HTTPException(409, "Условия изменились. Обновите карточку задачи.") from None
    description = (
        "Задача запустится один раз после выполнения условий и наступления срока по расписанию."
        if preview["scheduled"]
        else "Задача запустится один раз после выполнения условий."
    )
    if operation in {"pause", "cancel"}:
        description = "Ожидание остановится. Уже выполненные задачи и их результаты сохранятся."
    response = _confirm_page(
        request,
        task_id,
        "activation",
        _ACTIVATION_ACTIONS[operation] + "?",
        description,
        {
            "Задача": f"№{task_id}",
            "Версия плана": preview["revision"],
            "Условия": _activation_reason(preview["reason"]),
        },
        f"/web/tasks/{task_id}/activation/{operation}",
        preview["confirmation"],
        "Подтвердить",
        embedded_editor=_is_embedded(request, form),
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.post("/tasks/{task_id}/activation/{operation}")
async def task_activation_confirm(
    request: Request,
    operation: Literal["activate", "pause", "retry", "cancel"],
    task_id: int = Path(gt=0),
    confirmation: str = Form(..., max_length=1024),
    confirm: str = Form(""),
):
    from app.services.task_run_prerequisites import activation_service

    form = await request.form()
    _form_checked(request, form)
    if confirm != "yes":
        raise HTTPException(422, "Подтвердите действие")
    try:
        await activation_service.confirm(task_id, operation, confirmation)
    except (PermissionError, PlannerUnavailable):
        raise HTTPException(403, "Нет доступа к запуску") from None
    except (PlannerConflict, ValueError) as error:
        code = _error_code(error, "activation_changed")
        add_flash(request, "error", _activation_reason(code))
    return _task_redirect(task_id, embedded=_is_embedded(request, form))


@router.post("/tasks/{task_id}/delete/preview")
async def task_hub_delete_preview(request: Request, task_id: int = Path(gt=0), scope: str = Form("occurrence")):
    form = await request.form()
    _form_checked(request, form)
    from app.services.commands.task_deletion import task_deletion_service

    try:
        preview = await task_deletion_service.preview(task_id, scope=scope)
    except PermissionError:
        raise HTTPException(403, "Task deletion denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except ValueError:
        raise HTTPException(422, "Invalid delete scope") from None
    effects = preview.effects
    return _confirm_page(
        request,
        task_id,
        "delete",
        "Удалить задачу и связанные данные?",
        "Задача и все связанные запуски, задания (jobs), расписания, подписки на дайджест, диалоги и уникальные результаты будут удалены безвозвратно. Общие материалы других задач сохранятся.",
        {
            "Задач в серии": effects.occurrences,
            "Активных расписаний": effects.enabled_schedules,
            "Заданий в очереди": effects.queued_jobs,
            "Выполняющихся запусков": effects.running_jobs,
            "Запусков к удалению": effects.retained_run_receipts,
        },
        f"/tasks/{task_id}/delete",
        preview.confirmation,
        "Удалить задачу",
        delete_scope=scope,
        embedded_editor=_is_embedded(request, form),
    )


@router.post("/tasks/{task_id}/delete")
async def task_hub_delete(
    request: Request,
    task_id: int = Path(gt=0),
    confirmation: str = Form(...),
    scope: str = Form("occurrence"),
    confirm: str = Form(""),
):
    form = await request.form()
    _form_checked(request, form)
    if confirm != "yes":
        raise HTTPException(422, "Подтвердите удаление")
    from app.services.commands.task_deletion import task_deletion_service

    try:
        await task_deletion_service.confirm(task_id, scope=scope, confirmation=confirmation)
    except PermissionError:
        raise HTTPException(403, "Task deletion denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except (PlannerConflict, ValueError):
        raise HTTPException(409, "Подтверждение устарело; повторите удаление") from None
    add_flash(request, "success", "Задача и все связанные данные удалены")
    if _is_embedded(request, form):
        return HTMLResponse(
            "<!doctype html><html><body><script>"
            "if(window.parent!==window){window.parent.postMessage({type:'task-editor-close',refresh:true},window.location.origin);}"
            "</script></body></html>",
            status_code=200,
        )
    return RedirectResponse("/web/tasks", status_code=303)


@router.post("/tasks/{task_id}/schedule/preview")
async def task_hub_schedule_preview(
    request: Request,
    task_id: int = Path(gt=0),
    revision: int = Form(..., gt=0),
    enabled: Literal["yes", "no"] = Form("yes"),
):
    form = await request.form()
    _form_checked(request, form)
    from app.services.workspace import task_hub as hub

    try:
        card = await hub.card(task_id)
    except PermissionError:
        raise HTTPException(403, "Task unavailable") from None
    except (PlannerUnavailable, ValueError):
        raise HTTPException(404, "Task unavailable") from None
    trigger = card["task"]["trigger"]
    enabling = enabled == "yes"
    return _confirm_page(
        request,
        task_id,
        "schedule",
        "Включить расписание?" if enabling else "Выключить расписание?",
        (
            "Включение разрешает автоматические запуски по опубликованному выполнению."
            if enabling
            else "Выключение остановит будущие запуски; уже принятые задания и результаты сохранятся."
        ),
        {
            "Расписание": (trigger or {}).get("cron") or "не задано",
            "Часовой пояс": (trigger or {}).get("timezone") or card["task"]["timezone"],
            "Ревизия выполнения": revision,
        },
        f"/tasks/{task_id}/schedule",
        "",
        "Включить расписание" if enabling else "Выключить расписание",
        schedule_revision=revision,
        schedule_enabled=enabled,
        expected_version=card["task"]["version"],
        embedded_editor=_is_embedded(request, form),
    )


@router.post("/tasks/{task_id}/schedule")
async def task_hub_schedule_confirm(
    request: Request,
    task_id: int = Path(gt=0),
    revision: int = Form(..., gt=0),
    enabled: Literal["yes", "no"] = Form("yes"),
    expected_version: int = Form(...),
    confirm: str = Form(""),
):
    form = await request.form()
    _form_checked(request, form)
    if confirm != "yes":
        raise HTTPException(422, "Подтвердите изменение расписания")
    from app.services.workspace import task_hub as hub

    enabling = enabled == "yes"
    try:
        await hub.set_schedule(task_id, revision=revision, expected_version=expected_version, enabled=enabling)
    except PermissionError:
        raise HTTPException(403, "Task update denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except (PlannerConflict, ValueError):
        raise HTTPException(409, "Задача изменилась; обновите страницу") from None
    add_flash(request, "success", "Расписание включено" if enabling else "Расписание выключено")
    return _task_redirect(task_id, embedded=_is_embedded(request, form), saved=True)


@router.post("/tasks/{task_id}/decisions/preview")
async def task_hub_decision_preview(
    request: Request,
    task_id: int = Path(gt=0),
    reference: str = Form(..., max_length=96),
    outcome: Literal["accepted", "rejected"] = Form(...),
):
    form = await request.form()
    _form_checked(request, form)
    from app.services.commands.task_decisions import task_decision_service

    try:
        preview = await task_decision_service.preview(
            task_id, reference, outcome=outcome, perms=getattr(request.state, "web_perms", None)
        )
    except PermissionError:
        raise HTTPException(403, "Decision denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Решение недоступно") from None
    except (PlannerConflict, ValueError):
        raise HTTPException(409, "Задача изменилась; обновите страницу") from None
    accepted = outcome == "accepted"
    return _confirm_page(
        request,
        task_id,
        "decision",
        "Принять решение" if accepted else "Отклонить решение",
        "Подтверждение фиксирует ваш выбор; само по себе оно ничего не отправляет.",
        {"Решение": preview.get("label", "")},
        f"/tasks/{task_id}/decisions/decide",
        preview["confirmation"],
        "Подтвердить",
        reference=reference,
        outcome=outcome,
        target_revision=preview.get("target_revision"),
        source=preview.get("source"),
        reason_text=preview.get("reason"),
        embedded_editor=_is_embedded(request, form),
    )


@router.post("/tasks/{task_id}/decisions/decide")
async def task_hub_decision_confirm(
    request: Request,
    task_id: int = Path(gt=0),
    confirmation: str = Form(...),
    reason: str = Form(""),
    confirm: str = Form(""),
):
    form = await request.form()
    _form_checked(request, form)
    if confirm != "yes":
        raise HTTPException(422, "Подтвердите решение")
    from app.services.commands.task_decisions import task_decision_service

    try:
        outcome = await task_decision_service.decide(
            task_id, confirmation=confirmation, reason=reason, perms=getattr(request.state, "web_perms", None)
        )
    except PermissionError:
        raise HTTPException(403, "Decision denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Решение недоступно") from None
    except (PlannerConflict, ValueError):
        raise HTTPException(409, "Подтверждение устарело; повторите решение") from None
    add_flash(request, "success", f"Решение сохранено: {outcome.get('outcome', '')}")
    return _task_redirect(task_id, embedded=_is_embedded(request, form), saved=True)


@router.get("/tasks/{task_id}/automation")
async def task_automation_editor(request: Request, task_id: int = Path(gt=0)):
    from app.services.task_editor_drafts import read_draft
    from app.web.task_editor import load_editor_task

    task, values = await _editor_target(load_editor_task(task_id))
    draft: dict = {}
    try:
        draft = await read_draft(task_id) or {}
    except Exception:
        draft = {}
    merged = {**values, **draft} if draft else values
    step = (getattr(request, "query_params", None) or {}).get("step") or "type"
    notice = "Восстановлен сохранённый черновик настройки." if draft else None
    return await _render_create(request, None, None, "cloud", None, task=task, form=merged, step=step, notice=notice)


@router.post("/tasks/{task_id}/automation/draft")
async def task_automation_draft(request: Request, task_id: int = Path(gt=0)):
    from app.services.task_editor_drafts import save_draft
    from app.web.task_editor import load_editor_task

    form = await request.form()
    _form_checked(
        request,
        form,
        repeated=(
            "disk_key",
            "source_ids",
            "source_types",
            "platforms",
            "collection_content_types",
            "collection_engagement_types",
            "crm_connection_ids",
            "mail_connection_ids",
            "mail_grant_refs",
        ),
    )
    task, _ = await _editor_target(load_editor_task(task_id))
    try:
        raw_version = (form.get("expected_version") or "").strip()
        expected_version = int(raw_version) if raw_version.isdigit() else task.version
        await save_draft(task.id, expected_version, form, last_error="")
    except (PermissionError, PlannerConflict, ValueError):
        return JSONResponse({"ok": False}, status_code=409, headers={"Cache-Control": "no-store"})
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


async def _editor_target(operation):
    try:
        return await operation
    except PermissionError:
        raise HTTPException(403, "Task update denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except ValueError:
        raise HTTPException(409, "This execution plan requires its original editor") from None


@router.post("/tasks/{task_id}/automation")
async def task_automation_save(request: Request, task_id: int = Path(gt=0)):
    from app.core.database import async_session_maker
    from app.services.task_editor_drafts import save_draft
    from app.web.task_editor import load_editor_task, prepare_plan

    form = await request.form()
    _form_checked(
        request,
        form,
        repeated=(
            "disk_key",
            "source_ids",
            "source_types",
            "platforms",
            "collection_content_types",
            "collection_engagement_types",
            "crm_connection_ids",
            "mail_connection_ids",
            "mail_grant_refs",
        ),
    )
    task, _ = await _editor_target(load_editor_task(task_id))
    intent = form.get("intent")
    if intent == "scenario":
        return await _save_editor_scenario(request, form, task=task)
    if intent not in {"preview", "publish"}:
        raise HTTPException(422, "Invalid editor command")
    try:
        if form.get("expected_version") != str(task.version):
            raise PlannerConflict("stale_task")
        confirmation_token = (form.get("confirmation") or "").strip()
        async with async_session_maker() as session, session.begin():
            preview = await prepare_plan(
                session,
                task,
                form,
                browser_session=request.session,
                confirmation=confirmation_token if (intent == "publish" and confirmation_token) else None,
                direct_publish=(intent == "publish" and not confirmation_token),
            )
    except PermissionError:
        raise HTTPException(403, "Task update denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except (PlannerConflict, ValueError) as error:
        error_text = (
            "Задача изменилась. Сверьте настройки и повторите сохранение."
            if isinstance(error, PlannerConflict)
            else _editor_error(error)
        )
        if not isinstance(error, PlannerConflict):
            try:
                await save_draft(task.id, task.version, form, last_error=error_text)
            except Exception:
                pass
        return await _render_create(
            request,
            None,
            None,
            "cloud",
            None,
            form=form,
            task=task,
            step="main" if isinstance(error, PlannerConflict) else _editor_error_step(error, form),
            error=error_text,
            status=409 if isinstance(error, PlannerConflict) else 422,
        )
    if preview is not None:
        try:
            await save_draft(task.id, task.version, form, last_error="")
        except Exception:
            pass
        return await _render_create(
            request, None, None, "cloud", None, form=form, task=task, preview=preview, step="review"
        )
    add_flash(request, "success", "Настройки выполнения сохранены.")
    return _task_redirect(task_id, embedded=_is_embedded(request, form), saved=True, setup_saved=True)


@router.get("/tasks/vk-cities")
async def task_hub_vk_cities(
    request: Request,
    q: str = Query("", max_length=120),
    city_id: int | None = Query(None, gt=0),
):
    from app.services.collection.population import PopulationError
    from app.web.task_editor import editor_vk_cities

    if not _can(request, "plannertask"):
        raise HTTPException(403, "forbidden")
    try:
        result = await editor_vk_cities(q, city_id=city_id)
    except PermissionError:
        raise HTTPException(403, "Источник недоступен") from None
    except PopulationError as exc:
        return JSONResponse({"code": exc.code, "hint": exc.hint}, status_code=422)
    except ValueError as exc:
        return JSONResponse({"hint": _editor_error(exc)}, status_code=422)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.get("/tasks/discovery")
async def task_hub_discovery(
    request: Request,
    platform: Literal["vk", "telegram"] = Query("vk"),
    source_id: int | None = Query(None, gt=0),
    queries: str = Query(max_length=10050),
    queries_match: str = Query("any"),
    city: str = Query("", max_length=120),
    city_id: int | None = Query(None, gt=0),
    kinds: list[str] | None = Query(None),
    source_types: list[str] | None = Query(None),
    limit: int = Query(10, ge=1, le=1000),
):
    from app.services.collection.population import PopulationError
    from app.web.task_editor import discovery_kinds_from_source_types, editor_discovery

    if not _can(request, "plannertask"):
        raise HTTPException(403, "forbidden")
    active_platform = platform if isinstance(platform, str) and platform in {"vk", "telegram"} else "vk"
    resolved_kinds = kinds if isinstance(kinds, list) else None
    if resolved_kinds is None and isinstance(source_types, list) and source_types:
        resolved_kinds = discovery_kinds_from_source_types(source_types)
    resolved_limit = limit if isinstance(limit, int) else 10
    try:
        if resolved_kinds is None and resolved_limit == 10 and active_platform == "vk":
            result = await editor_discovery(source_id, queries, queries_match, city.strip(), city_id)
        else:
            kwargs = {
                "kinds": resolved_kinds,
                "limit": resolved_limit,
            }
            if active_platform != "vk":
                kwargs["platform"] = active_platform
            result = await editor_discovery(
                source_id,
                queries,
                queries_match,
                city.strip(),
                city_id,
                **kwargs,
            )
    except PermissionError:
        raise HTTPException(403, "Источник недоступен") from None
    except PopulationError as exc:
        return JSONResponse({"code": exc.code, "hint": exc.hint}, status_code=422)
    except ValueError as exc:
        return JSONResponse({"hint": _editor_error(exc)}, status_code=422)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.get("/tasks/discovery/sandbox")
async def task_discovery_sandbox(
    request: Request,
    platform: Literal["vk", "telegram"] = Query("vk"),
    source_id: PositiveInt | Literal[""] | None = Query(None),
    queries: str = Query("", max_length=10050),
    queries_match: Literal["any", "all"] = Query("any"),
    city: str = Query("", max_length=120),
    city_id: PositiveInt | Literal[""] | None = Query(None),
    kinds: list[str] = Query(default=[]),
    limit: int = Query(10, ge=1, le=1000),
    run: str = Query(""),
):
    from app.services.collection.population import PopulationError
    from app.web.task_editor import DEFAULT_DISCOVERY_KINDS, editor_discovery, sandbox_sources, sandbox_vk_sources

    if not _can(request, "plannertask") or not has_permission(get_current_user(), "source", ActionType.VIEW):
        raise HTTPException(403, "forbidden")
    # Native GET forms submit the enabled “Auto” option as source_id=.
    # Only this exact blank means no selection; explicit IDs stay positive integers.
    source_id = None if source_id == "" else source_id
    active_platform = platform if isinstance(platform, str) and platform in {"vk", "telegram"} else "vk"
    clean_city = "" if active_platform == "telegram" else city.strip()
    effective_city_id = None if (active_platform == "telegram" or city_id == "") else city_id
    should_run = bool(run == "1" or queries.strip())
    if should_run:
        selected_kinds = list(kinds) if (run == "1" or kinds) else list(DEFAULT_DISCOVERY_KINDS)
    else:
        selected_kinds = list(kinds) if kinds else list(DEFAULT_DISCOVERY_KINDS)

    refusal = None
    result = None
    try:
        if active_platform == "vk":
            vk_sources = await sandbox_vk_sources(source_id=source_id)
        else:
            vk_sources = await sandbox_sources(source_id=source_id, platform=active_platform)
    except PermissionError:
        raise HTTPException(403, "Источник недоступен") from None
    except PopulationError as exc:
        vk_sources = []
        refusal = {"code": exc.code, "hint": exc.hint}
        should_run = False

    if should_run:
        try:
            ed_kwargs = {
                "kinds": selected_kinds,
                "limit": limit,
                "split_commas": True,
            }
            if active_platform != "vk":
                ed_kwargs["platform"] = active_platform
            result = await editor_discovery(
                source_id,
                queries,
                queries_match,
                clean_city,
                effective_city_id,
                **ed_kwargs,
            )
        except PermissionError:
            raise HTTPException(403, "Источник недоступен") from None
        except PopulationError as exc:
            refusal = {"code": exc.code, "hint": exc.hint}
        except ValueError as exc:
            refusal = {"code": str(exc), "hint": _editor_error(exc)}

    normalized_queries = "\n".join(part.strip() for part in re.split(r"[,\n]", queries) if part.strip())
    selected_city_label = ""
    if result and result.get("city_id"):
        match_city = next((item for item in result.get("cities", []) if item.get("id") == result["city_id"]), None)
        if match_city:
            selected_city_label = ", ".join(
                part for part in (match_city.get("title"), match_city.get("region"), match_city.get("country")) if part
            )

    response = render(
        request,
        "web/task_discovery_sandbox.html",
        section="tasks",
        active_platform=active_platform,
        vk_sources=vk_sources,
        source_id=source_id,
        queries=queries,
        normalized_queries=normalized_queries,
        queries_match=queries_match,
        city=clean_city,
        city_id=result.get("city_id") if result else effective_city_id,
        selected_kinds=selected_kinds,
        limit=limit,
        result=result,
        refusal=refusal,
        selected_city_label=selected_city_label,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def _task_hub_chrome_context(request, *, scope="mine", status="open", priority=""):
    from app.core.tenant_context import current_tenant_id
    from app.services.workspace import task_hub as hub

    user = get_current_user()
    tenant_id = current_tenant_id()
    if user is None or type(tenant_id) is not int or tenant_id <= 0:
        return {
            "page": {
                "items": [],
                "scope": scope,
                "status_filter": status,
                "priority_filter": priority,
                "can_team": False,
                "can_manage": False,
            },
            "decisions": {"items": [], "total": 0},
            "can_create": False,
            "can_assist": False,
            "run_key": uuid4().hex,
        }
    return {
        "page": {
            "items": [],
            "scope": scope,
            "status_filter": status,
            "priority_filter": priority,
            "can_team": True,
            "can_manage": hub.can_manage_tasks(),
        },
        "decisions": await hub.pending_decisions(perms=getattr(request.state, "web_perms", None)),
        "can_create": has_permission(user, "plannertask", ActionType.CREATE),
        "can_assist": await _can_assist(),
        "run_key": uuid4().hex,
    }


@router.get("/tasks/calendar")
async def task_calendar(
    request: Request,
    year: int | None = Query(None, ge=1900, le=2099),
    month: int | None = Query(None, ge=1, le=12),
    before_planner: int | None = Query(None, gt=0),
    before_event: int | None = Query(None, gt=0),
    before_agent: int | None = Query(None, gt=0),
    after_agent_at: str | None = Query(None, max_length=80),
    after_agent_id: int | None = Query(None, gt=0),
    scope: Literal["mine", "team"] = "mine",
    status: Literal["all", "open", "todo", "in_progress", "done", "cancelled"] = "open",
    priority: Literal["", "low", "medium", "high", "critical"] = "",
    filter: list[str] | None = Query(None),
    boundary: Literal["local_only", "company", "cloud"] = "cloud",
):
    if (year is None) != (month is None):
        raise HTTPException(422, "Year and month must be supplied together")
    if any(value is not None for value in (before_agent, after_agent_at, after_agent_id)):
        raise HTTPException(422, "Agent calendar cursors are not supported")
    from app.services.workspace import task_hub as hub
    from app.services.workspace.task_surface import calendar_view
    from app.tasks.cron import resolve_tz

    active_filters = [item.strip() for item in (filter or []) if isinstance(item, str) and item.strip()]

    # The workspace's own zone is the only time source; the page takes no client-supplied timezone.
    timezone_name = resolve_tz(getattr(request.state, "tenant", None))
    data = await calendar_view(
        timezone_name=timezone_name,
        year=year,
        month=month,
        before_planner=before_planner,
        before_event=before_event,
        include_closed=True,
    )
    task_ids = [
        item["canonical_task_id"]
        for provider in data.get("providers", [])
        for item in provider.get("items", [])
        if isinstance(item.get("canonical_task_id"), int) and item["canonical_task_id"] > 0
    ]
    try:
        task_cards = (
            await hub.task_cards_by_ids(
                task_ids,
                scope=scope,
                status=status,
                priority=priority or None,
                filters=active_filters,
                timezone_name=timezone_name,
            )
            if task_ids
            else {}
        )
    except ValueError:
        raise HTTPException(422, "Invalid task query") from None
    if task_ids:
        filtered_providers = []
        for provider in data.get("providers", []):
            if provider.get("kind") == "planner" and provider.get("status") == "available":
                items = [
                    item
                    for item in provider.get("items", [])
                    if item.get("canonical_task_id") is None or item["canonical_task_id"] in task_cards
                ]
                filtered_providers.append({**provider, "items": items})
            else:
                filtered_providers.append(provider)
        data = {**data, "providers": filtered_providers}
    event_provider = next((p for p in data.get("providers", []) if p.get("kind") == "event"), None)
    calendar_sync_offers: list[dict[str, str]] = []
    if event_provider and event_provider.get("status") == "not_configured":
        from app.services.calendar.task_events import PROVIDER_LABELS

        from app.services.connections.visibility import hidden_for_user

        for provider in _calendar_connectors(request, hidden=await hidden_for_user(request.state.web_user)):
            calendar_sync_offers.append(
                {
                    "provider": provider,
                    "label": PROVIDER_LABELS[provider],
                    "href": f"/web/settings?tab=connections#conn-ws-{provider}",
                }
            )
    chrome = await _task_hub_chrome_context(request, scope=scope, status=status, priority=priority)
    chrome["page"]["items"] = list(task_cards.values())
    chrome["page"]["filters"] = active_filters
    return render(
        request,
        "web/task_calendar.html",
        section="tasks",
        active_tab="calendar",
        active_filters=active_filters,
        boundary=boundary,
        task_cards=task_cards,
        calendar_sync_offers=calendar_sync_offers,
        **chrome,
        **data,
    )


def _match_vk_source_id(token: str, sources: list[dict]) -> int | None:
    """Match a VK candidate identifier against already-authorized workspace VK sources."""
    clean = token.strip().lstrip("@").removeprefix("https://vk.com/").removeprefix("https://vk.ru/").rstrip("/")
    if not clean:
        return None
    candidates = [clean]
    for prefix in ("club", "public", "event"):
        if clean.lower().startswith(prefix) and clean[len(prefix) :].isdigit():
            candidates.append(f"-{clean[len(prefix) :]}")
    if clean.lower().startswith("id") and clean[2:].isdigit():
        candidates.append(clean[2:])
    lookup = {cand.casefold() for cand in candidates}
    for src in sources:
        if src.get("platform") == "vk" and str(src.get("external_id", "")).casefold() in lookup:
            return src["id"]
    return None


def _apply_sandbox_prefill(values: dict, selected: list, options: dict, params) -> tuple[bool, list[str]]:
    """Populate task creation defaults from `/web/tasks/discovery/sandbox` query params."""
    if not params:
        return False, []
    queries = (params.get("queries") or "").strip()
    city = (params.get("city") or "").strip()
    raw_city_id = (params.get("city_id") or "").strip()
    usernames_raw = (params.get("usernames") or "").strip()
    raw_list = params.getlist("candidates") if hasattr(params, "getlist") else (params.get("candidates") or [])
    if isinstance(raw_list, str):
        raw_list = [raw_list]
    raw_candidates = [str(item).strip() for item in raw_list if str(item).strip()][:50]
    req_platform = (params.get("platform") or "").strip()
    req_type = (params.get("task_type") or "").strip()
    has_payload = bool(queries or city or raw_city_id or usernames_raw or raw_candidates)
    if not has_payload and not (req_type == "social" and req_platform in options["platforms"]):
        return False, []

    platform = req_platform if req_platform in options["platforms"] else ("vk" if "vk" in options["platforms"] else "")
    if not platform:
        return False, []
    values["task_type"] = "social"
    values["platform"] = platform
    if queries:
        parts = [part.strip() for part in re.split(r"[,\n]", queries) if part.strip()]
        values["queries"] = "\n".join(parts)[:10050]
    if params.get("queries_match") in {"any", "all"}:
        values["queries_match"] = params.get("queries_match")
    if city:
        values["city"] = city[:120]
    if raw_city_id.isdigit() and int(raw_city_id) > 0:
        values["city_id"] = raw_city_id

    if usernames_raw:
        values["usernames"] = usernames_raw[:2000]
    unmatched_candidates: list[str] = []
    for token in raw_candidates:
        if platform == "telegram":
            clean_tok = token.strip().lstrip("@").casefold()
            matched_id = next(
                (
                    src["id"]
                    for src in options.get("sources", [])
                    if src.get("platform") == "telegram"
                    and str(src.get("external_id", "")).strip().lstrip("@").casefold() == clean_tok
                ),
                None,
            )
        else:
            matched_id = _match_vk_source_id(token, options.get("sources", []))
        if matched_id is not None:
            if matched_id not in selected:
                selected.append(matched_id)
        elif token not in unmatched_candidates:
            unmatched_candidates.append(token)
    if unmatched_candidates and not values.get("usernames"):
        if platform == "vk":
            unmatched_candidates = [
                f"club{token[1:]}" if re.fullmatch(r"-\d+", token) else f"id{token}" if token.isdigit() else token
                for token in unmatched_candidates
            ]
        values["usernames"] = "\n".join(unmatched_candidates)[:2000]
    return has_payload, unmatched_candidates


@router.get("/tasks/new")
async def task_quick_create(
    request: Request,
    origin: str | None = None,
    origin_id: int | None = Query(None, gt=0),
    boundary: str = "cloud",
    thread_id: int | None = Query(None, gt=0),
    source_id: int | None = Query(None, gt=0),
    scenario_id: int | None = Query(None, gt=0),
):
    return await _render_create(
        request, origin, origin_id, boundary, thread_id, source_id=source_id, scenario_id=scenario_id
    )


async def _render_create(
    request,
    origin,
    origin_id,
    boundary,
    thread_id,
    *,
    form=None,
    step="main",
    error=None,
    source_id=None,
    scenario_id=None,
    task=None,
    preview=None,
    status=None,
    notice=None,
    compose=False,
):
    from app.services.workspace import task_hub as hub
    from app.services.workspace.task_surface import quick_origin
    from app.tasks.cron import resolve_tz
    from app.web.task_editor import editor_options

    if task is None and not has_permission(get_current_user(), "plannertask", ActionType.CREATE):
        raise HTTPException(403, "Planner create access required")
    try:
        context = await quick_origin(origin=origin, origin_id=origin_id, boundary=boundary, thread_id=thread_id)
    except PermissionError:
        raise HTTPException(403, "Task source unavailable") from None
    except LookupError:
        raise HTTPException(404, "Task source unavailable") from None
    except ValueError:
        raise HTTPException(422, "Invalid task source") from None
    timezone_name = resolve_tz(getattr(request.state, "tenant", None))
    options = await editor_options()
    values = _form_values(form)
    if task is not None and error and values.get("task_type") in ("documents", "crm"):
        # Both compose and automation retry with submitted fields. The loss
        # of access is server state and cannot be inferred from those fields.
        from app.web.task_editor import load_editor_task

        _, current = await _editor_target(load_editor_task(task.id))
        values["disk_missing"] = current.get("disk_missing", False)
    selected = list(form.getlist("source_ids") if hasattr(form, "getlist") else values.get("source_ids", []))
    if form is None and task is None and context and context["kind"] == "timeline":
        # Manual by default. Only an explicit change to correspondence opts into an account-wide task.
        values.update(task_type="manual", mail_connection_ids=[])
        if any(
            row["id"] == context["connection_id"] and row.get("ready") and row.get("is_correspondence")
            for row in options.get("connections", [])
        ):
            values["mail_connection_ids"] = [str(context["connection_id"])]
    source = next((source for source in options["sources"] if source["id"] == source_id), None)
    if source_id and not context and not source:
        raise HTTPException(404, "Task source unavailable")
    if source and not context:
        values.update(
            platform=source["platform"],
            platforms=[source["platform"]],
            task_type="social",
        )
        if source.get("source_type") and not values.get("source_types"):
            values["source_types"] = [source["source_type"]]
        if source_id not in selected:
            selected = [*selected, source_id]
    prefilled_scenario_id = None
    if (
        (not context or context.get("kind") == "case")
        and scenario_id
        and any(key == scenario_id for key, _ in options["scenarios"])
    ):
        scenario_task_type = (options.get("scenario_task_types") or {}).get(str(scenario_id), "social")
        values.update(
            scenario_id=scenario_id,
            task_type=(
                "web"
                if scenario_task_type in {"documents", "general"}
                else (
                    "crm"
                    if scenario_task_type == "crm" and options.get("has_crm_connection")
                    else "mail" if scenario_task_type == "mail" else "social"
                )
            ),
            web_scenario_id=str(scenario_id) if scenario_task_type in {"documents", "general"} else "",
            crm_scenario_id=str(scenario_id) if scenario_task_type == "crm" else "",
        )
        prefilled_scenario_id = scenario_id
    if form is None and task is None and not context:
        query_params = getattr(request, "query_params", None)
        prefilled, unmatched_candidates = _apply_sandbox_prefill(values, selected, options, query_params)
        if prefilled and notice is None:
            if unmatched_candidates:
                notice = (
                    "Проверьте новые источники перед сохранением задачи — "
                    + ", ".join(unmatched_candidates[:10])
                    + ". Фразы будут фильтровать их публикации."
                )
            else:
                notice = (
                    "Параметры поиска перенесены из песочницы. "
                    "Укажите название и сохраните или откройте «Мастер настройки»."
                )
    owner_assignee_id = await hub.workspace_owner_id() if task is None else None
    params = request.query_params
    parent = source_parent(params.get("return_to")) if not task and not context else None
    if source and not context:
        parent = parent or "/web/sources"
    query = {}
    if _is_embedded(request):
        query["embedded"] = "1"
    if params.get("from") == "chat":
        query["from"] = "chat"
    if parent:
        query["return_to"] = parent
    from app.web.source_catalog import source_service_specs

    connector_states: dict[str, str] = {}
    if (
        getattr(getattr(request, "state", None), "web_user", None) is not None
        and getattr(getattr(request, "state", None), "tenant_id", None) is not None
    ):
        try:
            from app.services.social.vk_connections import without_vk_renewal
            from app.web.source_connect import panel_states

            with without_vk_renewal():
                connector_states = await panel_states(request)
        except Exception:
            connector_states = {}

    return render(
        request,
        "web/task_quick_create.html",
        status_code=status or (422 if error else 200),
        connectors=source_service_specs(),
        connector_states=connector_states,
        form_values=values,
        form_error=error,
        form_notice=notice,
        edit_step=step,
        editing_task=task,
        compose_editor=compose,
        can_assist=await _can_assist(),
        current_actor_id=owner_assignee_id or getattr(get_current_user(), "id", None),
        embedded_editor=request.query_params.get("embedded") == "1",
        editor_query="?" + urlencode(query) if query else "",
        cancel_href=(
            context["href"]
            if context
            else parent
            or (
                f"/scenarios/{scenario_id}"
                if scenario_id and values.get("scenario_id") == scenario_id
                else "/chat" if params.get("from") == "chat" else "/tasks"
            )
        ),
        plan_preview=preview,
        automation=options,
        prefilled_scenario_id=prefilled_scenario_id,
        selected_sources={str(source_id) for source_id in selected},
        section="tasks",
        context=context,
        members=await hub.members() if task is None or compose else [],
        timezone_name=timezone_name,
        origin=context["kind"] if context else None,
        origin_id=context["id"] if context else None,
        boundary=boundary,
        thread_id=thread_id,
    )


@router.post("/tasks/new")
async def task_quick_create_post(
    request: Request,
    title: str = Form(""),
    description: str = Form(""),
    due_date: str = Form(""),
    due_time: str = Form(""),
    assignee_id: str = Form(""),
    priority: str = Form("medium"),
    status: str = Form("todo"),
    visibility: str = Form("private"),
    origin: str | None = Form(None),
    origin_id: int | None = Form(None),
    boundary: str = Form("cloud"),
    thread_id: int | None = Form(None),
    cancel: str = Form(""),
):
    form = await request.form()
    _form_checked(
        request,
        form,
        repeated=(
            "disk_key",
            "source_ids",
            "source_types",
            "platforms",
            "collaborator_ids",
            "collection_content_types",
            "collection_engagement_types",
            "crm_connection_ids",
            "mail_connection_ids",
            "mail_grant_refs",
        ),
    )
    from app.core.database import async_session_maker
    from app.integrations.catalog.task_capabilities import TaskKind
    from app.services.workspace import task_hub as hub
    from app.services.workspace.task_surface import quick_origin
    from app.tasks.cron import resolve_tz
    from app.web.task_editor import editor_kind, prepare_plan

    intent = form.get("intent", "save")
    if intent == "scenario":
        return await _save_editor_scenario(request, form, origin, origin_id, boundary, thread_id)
    if intent == "delegate":
        if not await _can_assist():
            raise HTTPException(403, "Agent assistance unavailable")

    parent = source_parent(request.query_params.get("return_to")) if not origin else None
    embedded = _is_embedded(request, form)
    close = form.get("close_after_save") == "1" or bool(parent)
    if cancel:
        try:
            context = await quick_origin(origin=origin, origin_id=origin_id, boundary=boundary, thread_id=thread_id)
        except (PermissionError, LookupError, ValueError):
            context = None
        return RedirectResponse((context or {}).get("href") or parent or "/web/tasks", status_code=303)
    timezone_name = resolve_tz(getattr(request.state, "tenant", None))
    try:
        due_at, due_day = _deadline(due_date, due_time, timezone_name)
    except ValueError:
        return await _render_create(
            request,
            origin,
            origin_id,
            boundary,
            thread_id,
            form=form,
            step="timing",
            error="Проверьте дату и время срока.",
        )
    try:
        if intent == "delegate":
            from app.services.task_editor_drafts import clean_fields

            clean_fields(form)
        collaborator_ids = _parse_collaborator_ids(form)
        if collaborator_ids and visibility == "private":
            raise ValueError("collaborators_require_shared_visibility")
        default_assignee = (
            await hub.workspace_owner_id() or getattr(get_current_user(), "id", None)
            if "assignee_id" not in form
            else None
        )
        creation = dict(
            status=status,
            title=title.strip() or ("Новая задача — уточнить с агентом" if intent == "delegate" else ""),
            description=description,
            due_at=due_at,
            due_date=due_day,
            timezone_name=timezone_name,
            assignee_id=(int(assignee_id) if assignee_id.strip() else default_assignee),
            priority=priority,
            visibility=visibility,
            origin=origin,
            origin_id=origin_id,
            boundary=boundary,
            thread_id=thread_id,
        )
        kind = editor_kind(form, default=TaskKind.MANUAL)
        if intent in {"preview", "publish"} and kind != TaskKind.MANUAL:
            async with async_session_maker() as session, session.begin():
                task = await hub.create_task(**creation, session=session)
                if collaborator_ids:
                    version = await hub.sync_collaborators(
                        task.id,
                        collaborator_ids,
                        grants=_parse_grants(form, collaborator_ids),
                        expected_version=task.version,
                        session=session,
                    )
                    task = task.model_copy(update={"version": version})
                preview = await prepare_plan(
                    session,
                    task,
                    form,
                    direct_publish=(intent == "publish"),
                    browser_session=request.session,
                    creating=True,
                )
            if intent == "publish":
                if kind in (TaskKind.DOCUMENTS, TaskKind.CRM) and form.get("disk_draft"):
                    request.session["task_folder_returns"] = {
                        key: draft
                        for key, draft in request.session.get("task_folder_returns", {}).items()
                        if draft != form["disk_draft"]
                    }
                add_flash(request, "success", "Задача и настройки выполнения сохранены.")
                if parent and not embedded:
                    return RedirectResponse(parent, status_code=303)
                return _task_redirect(task.id, embedded=embedded, saved=True, close=close, setup_saved=True)
            return await _render_create(
                request, None, None, boundary, None, form=form, task=task, preview=preview, step="review", compose=True
            )
        if intent not in {"save", "delegate"}:
            raise ValueError("invalid_editor_intent")
        # Creation and collaborator validation form one operation: a rejected
        # membership leaves no orphan task behind.
        async with async_session_maker() as session, session.begin():
            task = await hub.create_task(**creation, session=session)
            if collaborator_ids:
                version = await hub.sync_collaborators(
                    task.id,
                    collaborator_ids,
                    grants=_parse_grants(form, collaborator_ids),
                    expected_version=task.version,
                    session=session,
                )
                task = task.model_copy(update={"version": version})
    except PermissionError:
        raise HTTPException(403, "Task source unavailable") from None
    except (PlannerUnavailable, LookupError):
        raise HTTPException(404, "Task source unavailable") from None
    except (PlannerConflict, ValueError) as error:
        error_step = "main"
        if intent in {"preview", "publish"}:
            error_step = _editor_error_step(error, form)
        return await _render_create(
            request,
            origin,
            origin_id,
            boundary,
            thread_id,
            form=form,
            step=error_step,
            error=_editor_error(error),
        )
    if intent == "delegate":
        from app.web.task_compose import delegate_response, has_substantive_task_input

        return await delegate_response(
            task,
            form,
            is_fresh_assist=not has_substantive_task_input(form, title=title, description=description),
        )
    if kind == TaskKind.DOCUMENTS and not form.get("disk_key"):
        from app.services.task_editor_drafts import save_draft

        try:
            await save_draft(
                task.id, task.version, {"task_type": "documents", "disk_limit": form.get("disk_limit", "100")}
            )
        except (PermissionError, ValueError, PlannerConflict, PlannerUnavailable):
            add_flash(request, "warning", "Задача создана. Настройки не сохранены. Выберите папку в мастере настройки.")
        else:
            add_flash(request, "success", "Черновик сохранён. Для запуска выберите папку.")
        return _task_redirect(task.id, embedded=embedded, edit=True, saved=True, close=close)
    add_flash(request, "success", "Задача создана. Запуск не начат.")
    if kind == TaskKind.MANUAL and form.get("plan_event") == "yes":
        return _task_redirect(task.id, embedded=embedded, saved=True, plan_event=True)
    if parent and not embedded:
        return RedirectResponse(parent, status_code=303)
    return _task_redirect(task.id, embedded=embedded, edit=True, saved=True, close=close)


def _editor_error_step(error, form) -> str:
    """Return the most relevant automation wizard step to re-open on validation error."""
    code = str(error)
    if code == "workspace_task_limit":
        return "schedule"
    if form and form.get("task_type") == "web":
        return "web"
    if form and form.get("task_type") == "documents":
        return "documents"
    if code == "mail_connection_required" or (form and form.get("task_type") == "mail"):
        return "mail"
    if code in {"crm_connector_required", "crm_read_not_released"} or (form and form.get("task_type") == "crm"):
        return "crm"
    if code in {
        "select_resource",
        "resource_unavailable",
        "source_limit",
        "max_sources_unavailable",
        "task_plan_platform_unsupported",
        "username_source_missing",
        "ambiguous_source_platform",
        "discovery_needs_phrases",
        "telegram_grant_required",
        "invalid_queries",
        "population_city_ambiguous",
        "population_city_invalid",
        "population_city_unknown",
        "population_auth_required",
        "api_1051",
        "city_requires_global_search",
    }:
        return "sources"
    if code == "invalid_read_window":
        return "period"
    if code in {"payer_consent_required", "payer_unavailable", "invalid_scenario"}:
        return "scenario"
    if code in {"invalid_schedule", "invalid_digest"}:
        return "schedule"
    return "main"


def _editor_error(error, *, fallback="Проверьте заполненные параметры и доступ к источникам."):
    messages = {
        "city_requires_global_search": (
            "Для поиска по городу оставьте источники пустыми " "или включите дополнительный поиск."
        ),
        "disk_removal_required": "Подтвердите удаление недоступных папок или восстановите подключение.",
        "disk_confirmation_required": "Снимите отметку и заново подтвердите папку Яндекс.Диска в этой задаче.",
        "disk_folder_required": "Выберите доступную папку диска. Если её нет в списке, проверьте подключение.",
        "invalid_disk_limit": "Укажите лимит от 1 до 1000.",
        "mail_connection_required": "Выберите доступный аккаунт почты или мессенджера в задаче.",
        "erp_unavailable": "Для 1С нет разрешённой операции чтения в задачах.",
        "crm_connector_required": "Подключите и подтвердите CRM (Битрикс24) в настройках, чтобы создать CRM-задачу.",
        "crm_read_not_released": "Чтение данных из CRM отключено в текущей конфигурации развёртывания.",
        "ambiguous_source_platform": "Укажите ссылку vk.com или t.me для каждой платформы.",
        "username_source_missing": "Добавьте указанный username в источники или поручите подключение агенту.",
        "invalid_editor_draft": "Слишком много данных для передачи агенту. Сократите запрос.",
        "select_resource": "Выберите хотя бы один источник.",
        "source_limit": "Достигнут лимит источников. Выберите уже подключённый источник.",
        "max_sources_unavailable": "Выберите чат или канал MAX, где бот является администратором.",
        "task_plan_platform_unsupported": "Выбранная платформа пока не поддерживается для сбора.",
        "invalid_read_window": "Укажите корректную дату начала (и дату окончания для диапазона).",
        "resource_unavailable": "Выбранный источник недоступен. Проверьте подключение и выберите источник снова.",
        "discovery_needs_phrases": "На каждой платформе выберите источники или укажите фразы для поиска.",
        "population_city_ambiguous": "Найдено несколько городов с таким названием. Выберите нужный город из списка.",
        "population_city_invalid": "Выберите город из результатов текущего поиска.",
        "population_city_unknown": "Город не найден. Проверьте название.",
        "population_search_unsupported": "Платформа или выбранный тип поиска не поддерживается.",
        "telegram_grant_required": (
            "Для сбора и поиска в Telegram подключите Telegram-аккаунт в разделе "
            "«Настройки → Telegram в пространстве» и повторите сохранение."
        ),
        "population_auth_required": (
            "Для поиска людей и сообществ нужен личный аккаунт VK. "
            "Подключите его («Подключить или обновить доступ к VK» ниже) и повторите сохранение."
        ),
        "api_1051": "VK запретил поиск для этого подключения.",
        "invalid_queries": "Введите до 50 фраз, не длиннее 200 символов каждая.",
        "preview_required": "Параметры изменились или подтверждение устарело. Проверьте настройки снова.",
        "invalid_execution_plan": "Проверьте источники, период сбора и расписание.",
        "payer_consent_required": "Для анализа нужно разрешение на оплату из вашего аккаунта.",
        "payer_unavailable": "Подключите личный платёжный аккаунт, чтобы запускать анализ.",
        "workspace_task_limit": "Достигнут лимит расписаний. Приостановите другое расписание или смените тариф.",
        "invalid_digest": "Для дайджеста выберите сценарий анализа.",
        "collaborators_require_shared_visibility": (
            "Чтобы добавить соисполнителей, выберите видимость «Команде» или «Всем в пространстве»."
        ),
        "invalid_collaborator": "Проверьте выбранных соисполнителей и повторите сохранение.",
        "collaborator_unavailable": (
            "Выбранный соисполнитель не является активным участником пространства. Снимите выбор и повторите."
        ),
    }
    return messages.get(str(error), fallback)


async def _save_editor_scenario(
    request, form, origin=None, origin_id=None, boundary="cloud", thread_id=None, *, task=None, compose=False
):
    from starlette.datastructures import FormData

    from app.services.ai.scenario import PlanLimitError
    from app.services.ai.scenario_schema import ScenarioSchemaError
    from app.web.task_editor import create_editor_scenario

    try:
        scenario = await create_editor_scenario(form)
    except PermissionError:
        raise HTTPException(403, "Scenario creation denied") from None
    except (ValueError, PlanLimitError, ScenarioSchemaError):
        return await _render_create(
            request,
            origin,
            origin_id,
            boundary,
            thread_id,
            form=form,
            task=task,
            compose=compose,
            step="scenario",
            error="Не удалось создать сценарий. Проверьте название, инструкцию и лимит сценариев.",
        )
    replaced = {"scenario_id", "scenario_name", "scenario_prompt"}
    values = FormData(
        [*((k, v) for k, v in form.multi_items() if k not in replaced), ("scenario_id", str(scenario.id))]
    )
    return await _render_create(
        request,
        origin,
        origin_id,
        boundary,
        thread_id,
        form=values,
        task=task,
        compose=compose,
        step="scenario",
        notice="Сценарий создан и выбран для задачи.",
    )


@router.get("/tasks/{task_id:int}")
async def task_hub_detail(request: Request, task_id: int = Path(gt=0)):
    return await _render_card(request, task_id, step="summary" if request.query_params.get("edit") == "1" else None)


@router.get("/tasks/{task_id:int}/process")
async def task_process(
    request: Request, task_id: int = Path(gt=0, le=2**31 - 1), before: int | None = Query(None, gt=0, le=2**31 - 1)
):
    from app.web.nav import allows, section_of
    from app.web.task_process import ProcessUnavailable, process_layout

    results_section = section_of(f"/web/tasks/{task_id}/results")
    try:
        layout = await process_layout(
            task_id,
            editing=request.query_params.get("edit") == "1",
            before=before,
            allow_results=bool(results_section and allows(results_section, getattr(request.state, "web_perms", None))),
        )
    except ProcessUnavailable:
        layout = {"unavailable": True}
    except PermissionError:
        raise HTTPException(403, "Task unavailable") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    response = render(
        request,
        "web/_task_process.html",
        activation_reason=_activation_reason,
        embedded_editor=request.query_params.get("embedded") == "1",
        **layout,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.post("/tasks/{task_id:int}/process")
async def update_task_process(request: Request, task_id: int = Path(gt=0, le=2**31 - 1)):
    from app.web.task_process import ProcessUnavailable, save_process_edge

    form = await request.form()
    _form_checked(request, form)
    try:
        await save_process_edge(task_id, form)
    except PermissionError:
        raise HTTPException(403, "Task unavailable") from None
    except PlannerConflict as error:
        if str(error) == "stale_version":
            return JSONResponse({"error": "Задача изменилась. Обновите схему и повторите правку."}, status_code=409)
        return JSONResponse(
            {"error": "Связь не сохранена. Проверьте, нет ли повтора или цикла в зависимостях."}, status_code=409
        )
    except (PlannerUnavailable, ProcessUnavailable, ValueError):
        return JSONResponse({"error": "Связь недоступна. Проверьте задачи и условие."}, status_code=400)
    return JSONResponse({"saved": True})


_NOTE_HEADERS = {"Cache-Control": "private, no-store"}


def _note_page(request, page):
    from app.web.deps import human_datetime

    zone = request_timezone(request)
    for item in page["items"]:
        item["created_at"] = human_datetime(item["created_at"], tz=zone)
    return JSONResponse(page, headers=_NOTE_HEADERS)


async def _read_note_uploads(form) -> list[tuple[str | None, str | None, bytes]]:
    from starlette.datastructures import UploadFile

    from app.services.workspace.task_note_attachments import (
        MAX_NOTE_ATTACHMENTS_COUNT,
        MAX_NOTE_ATTACHMENTS_TOTAL_BYTES,
        NoteAttachmentError,
    )

    uploads: list[tuple[str | None, str | None, bytes]] = []
    running_total = 0
    for item in form.getlist("files"):
        if not isinstance(item, UploadFile):
            continue
        if not item.filename and not item.size:
            continue
        if len(uploads) >= MAX_NOTE_ATTACHMENTS_COUNT:
            raise NoteAttachmentError(
                "too_many_files",
                f"Можно прикрепить не более {MAX_NOTE_ATTACHMENTS_COUNT} файлов к одной заметке.",
            )
        remaining = MAX_NOTE_ATTACHMENTS_TOTAL_BYTES - running_total
        chunk = await item.read(remaining + 1)
        if not item.filename and not chunk:
            continue
        if len(chunk) > remaining:
            raise NoteAttachmentError(
                "files_too_large",
                "Суммарный размер файлов не должен превышать 5 МБ.",
            )
        running_total += len(chunk)
        uploads.append((item.filename, item.content_type, chunk))
    return uploads


@router.get("/tasks/{task_id:int}/notes")
@router.post("/tasks/{task_id:int}/notes")
async def task_card_notes(request: Request, task_id: int = Path(gt=0)):
    from app.services.workspace.task_note_attachments import NoteAttachmentError
    from app.services.workspace.task_notes import append_note, note_history

    try:
        if request.method == "POST":
            form = await request.form()
            _form_checked(request, form)
            if form.get("team") not in (None, "on"):
                raise ValueError("invalid_audience")
            parent = form.get("reply_to_id")
            if parent is not None and not isinstance(parent, str):
                raise ValueError("invalid_parent")
            uploads = await _read_note_uploads(form)
            page = await append_note(
                task_id,
                form.get("body"),
                team=form.get("team") == "on",
                reply_to=UUID(parent) if parent else None,
                files=uploads,
            )
        else:
            params = request.query_params
            if "note" in params and "before" in params:
                raise ValueError("invalid_cursor")
            page = await note_history(
                task_id,
                focus=UUID(params["note"]) if "note" in params else None,
                before=UUID(params["before"]) if "before" in params else None,
            )
    except NoteAttachmentError as exc:
        return JSONResponse({"detail": exc.user_message, "code": exc.code}, status_code=422, headers=_NOTE_HEADERS)
    except (PermissionError, PlannerUnavailable, ValueError):
        raise HTTPException(404, "Note unavailable", headers=_NOTE_HEADERS) from None
    except SQLAlchemyError:
        raise HTTPException(503, "Notes unavailable", headers=_NOTE_HEADERS) from None
    return _note_page(request, page)


@router.patch("/tasks/{task_id:int}/notes/{note_id}")
@router.delete("/tasks/{task_id:int}/notes/{note_id}")
async def task_card_note_change(request: Request, note_id: UUID, task_id: int = Path(gt=0)):
    from app.services.workspace.task_note_attachments import NoteAttachmentError
    from app.services.workspace.task_notes import delete_note, edit_note

    try:
        form = await request.form()
        _form_checked(request, form)
        if request.method == "DELETE":
            page = await delete_note(task_id, note_id)
        else:
            version = form.get("edit_version")
            if not isinstance(version, str) or len(version) > 48:
                raise ValueError("invalid_note_version")
            expected = datetime.fromisoformat(version) if version else None
            if expected is not None and expected.utcoffset() is None:
                raise ValueError("invalid_note_version")
            remove_ids = [
                UUID(val.strip())
                for val in form.getlist("remove_attachment_id")
                if isinstance(val, str) and val.strip()
            ]
            uploads = await _read_note_uploads(form)
            page = await edit_note(
                task_id,
                note_id,
                form.get("body"),
                expected_updated_at=expected,
                remove_attachment_ids=remove_ids,
                files=uploads,
            )
    except NoteAttachmentError as exc:
        return JSONResponse({"detail": exc.user_message, "code": exc.code}, status_code=422, headers=_NOTE_HEADERS)
    except PlannerConflict:
        raise HTTPException(409, "Note changed", headers=_NOTE_HEADERS) from None
    except (PermissionError, PlannerUnavailable, ValueError):
        raise HTTPException(404, "Note unavailable", headers=_NOTE_HEADERS) from None
    except SQLAlchemyError:
        raise HTTPException(503, "Notes unavailable", headers=_NOTE_HEADERS) from None
    return _note_page(request, page)


@router.get("/tasks/{task_id:int}/notes/{note_id}/attachments/{attachment_id}")
async def task_card_note_attachment_download(
    request: Request,
    note_id: UUID,
    attachment_id: UUID,
    task_id: int = Path(gt=0),
    inline: int = Query(0),
):
    from urllib.parse import quote

    from fastapi.responses import Response

    from app.services.workspace.task_note_attachments import NoteAttachmentError
    from app.services.workspace.task_notes import get_note_attachment

    try:
        filename, content_type, data = await get_note_attachment(task_id, note_id, attachment_id)
    except (PermissionError, PlannerUnavailable, NoteAttachmentError, ValueError):
        raise HTTPException(404, "Attachment unavailable", headers=_NOTE_HEADERS) from None
    except SQLAlchemyError:
        raise HTTPException(503, "Attachment unavailable", headers=_NOTE_HEADERS) from None
    encoded = quote(filename, safe="")
    safe_inline_images = ("image/png", "image/jpeg", "image/webp", "image/gif")
    disposition = "inline" if inline == 1 and content_type in safe_inline_images else "attachment"
    return Response(
        content=data,
        media_type=content_type,
        headers={
            **_NOTE_HEADERS,
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{encoded}",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _parse_results_run_id(raw: str | None) -> int | None:
    if raw in (None, ""):
        return None
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 18 or not 0 < int(raw) < 2**63:
        raise HTTPException(404, "Task results unavailable")
    return int(raw)


@router.get("/tasks/{task_id:int}/results", response_class=HTMLResponse)
async def task_hub_results(
    request: Request,
    task_id: int = Path(gt=0),
    partial: int = Query(0),
    sort: Literal["asc", "desc"] = Query("desc"),
    run_id: str | None = Query(None),
):
    from app.services.workspace.task_results_view import task_results_payload

    selected_run_id = _parse_results_run_id(run_id)
    try:
        if selected_run_id is None:
            payload = await task_results_payload(task_id, sort=sort)
        else:
            payload = await task_results_payload(task_id, sort=sort, run_id=selected_run_id)
    except PermissionError:
        raise HTTPException(403, "Task results unavailable") from None
    except (PlannerUnavailable, ValueError):
        raise HTTPException(404, "Task results unavailable") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Task results unavailable") from None

    from app.web.digests import task_digest_link

    template_name = "web/_task_results_content.html" if partial == 1 else "web/task_results_page.html"
    response = render(
        request,
        template_name,
        digest_link=await task_digest_link(task_id),
        section="tasks",
        is_partial=(partial == 1),
        selected_run_id=selected_run_id,
        selected_run_workspace_id=getattr(request.state, "tenant_id", None),
        **payload,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.get("/tasks/{task_id:int}/results/export/{kind}/{run_id:int}/{item_id:int}/{fingerprint}/{fmt}")
async def task_result_download(
    task_id: int,
    kind: Literal["web", "analysis", "digest"],
    run_id: int,
    item_id: int,
    fingerprint: str = Path(pattern=r"^[0-9a-f]{64}$"),
    fmt: Literal["docx", "pdf", "xlsx", "csv"] = Path(),
):
    from fastapi.responses import Response
    from starlette.concurrency import run_in_threadpool

    from app.services.workspace.task_results_view import task_results_payload
    from app.web.result_answers import export, find_answer

    try:
        payload = await task_results_payload(task_id)
    except PermissionError:
        raise HTTPException(403, "Task results unavailable") from None
    except (PlannerUnavailable, ValueError):
        raise HTTPException(404, "Task unavailable") from None

    answer = find_answer(payload, kind, run_id, item_id, fingerprint)
    if not answer or fmt not in answer.formats:
        raise HTTPException(404, "Answer unavailable")
    try:
        data, mime = await run_in_threadpool(export, answer, fmt, run_id)
    except (ImportError, OSError):
        raise HTTPException(503, "Export unavailable") from None
    except ValueError:
        raise HTTPException(422, "Answer cannot be exported") from None
    return Response(
        data,
        media_type=mime,
        headers={
            "Content-Disposition": f'attachment; filename="task-{task_id}-{kind}-{run_id}-{item_id}.{fmt}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/tasks/{task_id:int}/results/engagement", response_class=HTMLResponse)
async def task_hub_results_engagement(
    request: Request,
    task_id: int = Path(gt=0),
    source_id: int = Query(gt=0),
    external_id: str = Query(min_length=1, max_length=128),
    kind: Literal["reactions", "comments"] = Query(...),
):
    from app.services.workspace.task_results_view import fetch_task_post_engagement

    try:
        result = await fetch_task_post_engagement(
            task_id,
            source_id=source_id,
            external_id=external_id,
            kind=kind,
        )
    except PermissionError:
        raise HTTPException(403, "Task results unavailable") from None
    except (PlannerUnavailable, LookupError, ValueError):
        raise HTTPException(404, "Task result item unavailable") from None

    return render(request, "web/_post_engagement_body.html", **result)


@router.get("/tasks/{task_id:int}/results/posts", response_class=HTMLResponse)
async def task_hub_results_posts(
    request: Request,
    task_id: int = Path(gt=0),
    list_kind: Literal["conclusion", "digest", "unanalyzed", "collected"] = Query(..., alias="list"),
    ref_id: int | None = Query(None, gt=0),
    offset: int = Query(0, ge=0),
    limit: int = Query(10, ge=1, le=50),
    sort: Literal["asc", "desc"] = Query("desc"),
    run_id: str | None = Query(None),
):
    from app.services.workspace.task_results_view import task_results_posts_page

    selected_run_id = _parse_results_run_id(run_id)
    page_kwargs = {
        "list_kind": list_kind,
        "ref_id": ref_id,
        "offset": offset,
        "limit": limit,
        "sort": sort,
    }
    if selected_run_id is not None:
        page_kwargs["run_id"] = selected_run_id
    try:
        page = await task_results_posts_page(task_id, **page_kwargs)
    except PermissionError:
        raise HTTPException(403, "Task results unavailable") from None
    except (PlannerUnavailable, LookupError, ValueError):
        raise HTTPException(404, "Task result posts unavailable") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Task result posts unavailable") from None

    return render(request, "web/_post_evidence_items.html", **page)


@router.get("/tasks/{task_id:int}/results/video", response_class=JSONResponse)
async def task_hub_results_video(
    request: Request,
    task_id: int = Path(gt=0),
    source_id: int = Query(gt=0),
    external_id: str = Query(min_length=1, max_length=128),
    video: str = Query(min_length=3, max_length=64),
):
    from app.services.workspace.task_results_view import resolve_task_post_video_player

    try:
        result = await resolve_task_post_video_player(
            task_id,
            source_id=source_id,
            external_id=external_id,
            video=video,
        )
    except PermissionError:
        raise HTTPException(403, "Task results unavailable") from None
    except (PlannerUnavailable, LookupError, ValueError):
        raise HTTPException(404, "Task result video unavailable") from None

    return JSONResponse(result)


async def _can_assist():
    from app.services.task_chat import task_chat_service

    return await task_chat_service.ai_chat_available()


@router.get("/tasks/{task_id}/compose")
async def task_compose_get(request: Request, task_id: int = Path(gt=0)):
    from app.web.task_compose import compose_get

    try:
        return await compose_get(request, task_id)
    except PermissionError:
        raise HTTPException(403, "Task editing unavailable") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None


@router.post("/tasks/{task_id}/compose")
async def task_compose_post(request: Request, task_id: int = Path(gt=0)):
    from app.web.task_compose import save_existing

    try:
        return await save_existing(request, task_id)
    except PermissionError:
        raise HTTPException(403, "Task editing unavailable") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except (PlannerConflict, ValueError) as error:
        form = await request.form()
        from app.services.planner.canonical_tasks import task_service
        from app.services.task_editor_drafts import save_draft

        try:
            task = await task_service.get(task_id)
        except LookupError:
            raise HTTPException(404, "Task unavailable") from None
        error_text = (
            "Задача изменилась. Сверьте данные с карточкой перед сохранением."
            if isinstance(error, PlannerConflict)
            else _editor_error(error)
        )
        if not isinstance(error, PlannerConflict):
            try:
                await save_draft(task.id, task.version, form, last_error=error_text)
            except Exception:
                pass
        step = (
            "main"
            if isinstance(error, PlannerConflict) or form.get("intent") not in {"preview", "publish"}
            else _editor_error_step(error, form)
        )
        return await _render_create(
            request,
            None,
            None,
            "cloud",
            None,
            task=task,
            form=form,
            compose=True,
            step=step,
            error=error_text,
            status=409 if isinstance(error, PlannerConflict) else 422,
        )


@router.post("/tasks/{task_id}/quick-action")
async def task_hub_quick_action(
    request: Request,
    task_id: int = Path(gt=0),
    operation: Literal["close", "postpone", "start", "resume", "todo", "cancel"] = Form(...),
    expected_version: int = Form(0),
    return_to: str = Form("/web/tasks"),
):
    form = await request.form()
    _form_checked(request, form)
    from app.services.workspace import task_hub as hub

    try:
        notice = await hub.quick_action(
            task_id,
            operation=operation,
            expected_version=expected_version if expected_version > 0 else None,
        )
    except PermissionError:
        raise HTTPException(403, "Task action denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except (PlannerConflict, ValueError):
        add_flash(request, "warning", "Задача изменилась; обновите список и повторите действие.")
        target = return_to if (return_to and return_to.startswith("/web/tasks")) else "/web/tasks"
        return RedirectResponse(target, status_code=303)
    add_flash(request, "success", notice)
    target = return_to if (return_to and return_to.startswith("/web/tasks")) else "/web/tasks"
    return RedirectResponse(target, status_code=303)


@router.post("/tasks/{task_id:int}/sync-scenario")
async def task_hub_sync_scenario(request: Request, task_id: int = Path(gt=0)):
    """Publish a new TaskPlanRevision syncing this task's methodology to its live AgentScenario."""
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.task_execution_plans import execution_plan_service

    form = await request.form()
    _form_checked(request, form)
    raw_ver = (form.get("expected_version") or "").strip()
    expected_version = int(raw_ver) if raw_ver.isdigit() else None
    embedded = _is_embedded(request, form)

    try:
        res = await execution_plan_service.sync_task_scenario(
            task_id,
            expected_version=expected_version,
            source="scenario_sync",
        )
    except PermissionError:
        raise HTTPException(403, "Task update denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except PlannerConflict:
        add_flash(request, "warning", "Задача изменилась. Обновите карточку и повторите применение.")
        return _task_redirect(task_id, embedded=embedded, edit=True)
    except ExecutionPlanError as err:
        code = str(err)
        if code in {"model_not_accessible_to_payer", "model_not_in_plan", "model_unavailable"}:
            add_flash(request, "error", "Новая модель сценария недоступна плательщику задачи.")
        else:
            add_flash(request, "error", "Не удалось применить обновление сценария.")
        return _task_redirect(task_id, embedded=embedded, edit=True)

    if res.get("status") == "synced":
        add_flash(request, "success", f"✓ Методика задачи обновлена (версия v{res['revision']}).")
    else:
        add_flash(request, "info", "Методика задачи уже совпадает с актуальным сценарием.")
    return _task_redirect(task_id, embedded=embedded, edit=True, saved=True)


@router.post("/tasks/{task_id:int}/methodology")
async def task_hub_save_methodology(request: Request, task_id: int = Path(gt=0)):
    """Save inline methodology edits as a task-local revision or base scenario update."""
    from app.core.database import async_session_maker
    from app.core.pii import PIIError, decrypt_pii
    from app.services.ai.scenario import PlanLimitError
    from app.services.ai.scenario_schema import ScenarioSchemaError
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.planner.canonical_tasks import task_service as canonical_tasks
    from app.services.task_execution_plans import _primary_scenario_id_from_plan_dict, execution_plan_service
    from app.types import ActionType, ScenarioTaskType
    from app.web.scenarios import _draft_from_form, _load_models_for_request

    form = await request.form()
    _form_checked(
        request,
        form,
        repeated=(
            "analysis_types",
            "focus_options",
            "prompt_variables",
            "scope_sentiment_categories",
            "scope_topic_presets",
            "scope_intent_categories",
            "sync_task_ids",
        ),
    )
    embedded = _is_embedded(request, form)
    attempt = str(form.get("_methodology_attempt") or "")

    def failed_save() -> RedirectResponse:
        response = _task_redirect(task_id, embedded=embedded, edit=True)
        if re.fullmatch(r"[0-9a-f-]{36}", attempt):
            location, fragment, anchor = response.headers["location"].partition("#")
            response.headers["location"] = f"{location}&methodology_failed={attempt}{fragment}{anchor}"
        return response

    save_mode = (form.get("save_mode") or "task_override").strip()
    if save_mode not in {"task_override", "update_scenario"}:
        raise HTTPException(422, "Invalid save_mode")
    if save_mode == "update_scenario" and not perms_can(request, "agentscenario", "update"):
        raise HTTPException(403, "Scenario update denied")

    raw_ver = (form.get("expected_version") or "").strip()
    expected_version = int(raw_ver) if raw_ver.isdigit() else None
    template_selected = "template_scenario_id" in form
    scenario_id = None
    template_signature = None
    template_edited = False
    if template_selected:
        if save_mode != "task_override" or expected_version is None:
            raise HTTPException(422, "Invalid template change")
        raw_id = str(form.get("template_scenario_id") or "").strip()
        if raw_id and (not re.fullmatch(r"[1-9][0-9]{0,17}", raw_id)):
            raise HTTPException(422, "Invalid template id")
        scenario_id = int(raw_id) if raw_id else None
        template_signature = (str(form.get("template_signature") or "") or None) if scenario_id is not None else None
        if scenario_id is not None and not re.fullmatch(r"[a-f0-9]{64}", template_signature or ""):
            raise HTTPException(422, "Invalid template signature")
        template_edited = scenario_id is not None and form.get("template_edited") == "1"

    async def read_draft(snapshot):
        wired_model_id = (
            snapshot.get("text_llm_model_id")
            or snapshot.get("image_llm_model_id")
            or snapshot.get("video_llm_model_id")
        )
        eligible_models = await _load_models_for_request(request, wired_model_id=wired_model_id)
        return _draft_from_form(
            form,
            eligible_models=eligible_models,
            forced_task_type=ScenarioTaskType.normalize(snapshot.get("task_type")),
        )

    model_note = None
    try:
        if template_selected:
            draft = None
            if template_edited:
                preview = await execution_plan_service.preview_instruction_template(task_id, scenario_id=scenario_id)
                draft, model_note = await read_draft(preview["methodology"])
            res = await execution_plan_service.apply_instruction_template(
                task_id,
                scenario_id=scenario_id,
                expected_version=expected_version,
                expected_template_signature=template_signature,
                draft=draft,
            )
        else:
            async with async_session_maker() as session:
                identity = await canonical_tasks.action_actor(session, ActionType.VIEW)
                task_row = await canonical_tasks._task(session, task_id, identity)
                stored = await execution_plan_service._revision(session, task_row)
                if stored is None:
                    raise HTTPException(404, "Task plan unavailable")
                try:
                    raw_def = json.loads(decrypt_pii(stored.definition_encrypted))
                except (PIIError, ValueError, TypeError):
                    raise HTTPException(422, "Task plan unreadable") from None
                sid = _primary_scenario_id_from_plan_dict(raw_def.get("plan"))
                if sid is None:
                    raise HTTPException(422, "Task has no attached scenario")
                pinned_snap = ((raw_def.get("methodology") or {}).get("scenarios") or {}).get(str(sid)) or {}
            draft, model_note = await read_draft(pinned_snap)
            sync_task_ids = [
                int(str(value).strip())
                for value in form.getlist("sync_task_ids")
                if str(value).strip().isdigit() and int(str(value).strip()) > 0
            ]
            res = await execution_plan_service.save_task_methodology(
                task_id,
                draft=draft,
                save_mode=save_mode,
                expected_version=expected_version,
                sync_task_ids=sync_task_ids,
            )
    except PermissionError:
        raise HTTPException(403, "Update denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except PlannerConflict as err:
        message = (
            "Шаблон изменился. Выберите его снова, чтобы увидеть актуальные настройки."
            if str(err) == "instruction_template_changed"
            else "Задача уже изменилась. Показана свежая версия; предыдущие правки не применены."
        )
        add_flash(request, "warning", message)
        return _task_redirect(task_id, embedded=embedded, edit=True)
    except (ExecutionPlanError, PlanLimitError, ScenarioSchemaError) as err:
        code = str(err)
        if code in {"model_not_accessible_to_payer", "model_not_in_plan", "model_unavailable"}:
            add_flash(request, "error", "Выбранная модель недоступна плательщику задачи.")
        elif code == "payer_consent_required":
            add_flash(request, "error", "Добавить анализ должен участник, от имени которого работает расписание.")
        elif code == "instruction_requires_analysis":
            add_flash(request, "error", "Эта задача анализирует ранее собранные публикации. Выберите шаблон анализа.")
        else:
            add_flash(request, "error", f"Не удалось сохранить методику: {code}")
        return failed_save()
    except ValueError as err:
        add_flash(request, "error", str(err))
        return failed_save()

    if model_note:
        add_flash(request, "info", model_note)
    if template_selected:
        action = "Анализ отключён" if scenario_id is None else "Сценарий задачи изменён"
        add_flash(request, "success", f"{action} (версия v{res['revision']}).")
    elif save_mode == "update_scenario":
        add_flash(request, "success", f"✓ Исходный сценарий и задача обновлены (версия v{res['revision']}).")
        other_sync = res.get("other_sync") or {}
        if other_sync.get("synced"):
            add_flash(request, "success", f"Синхронизированы другие задачи: {len(other_sync['synced'])}")
        if other_sync.get("skipped"):
            add_flash(request, "warning", f"Пропущены другие задачи: {len(other_sync['skipped'])}")
    else:
        add_flash(request, "success", f"✓ Методика сохранена только для этой задачи (версия v{res['revision']}).")
    return _task_redirect(task_id, embedded=embedded, edit=True, saved=True)


@router.post("/tasks/{task_id:int}/methodology/save-as-scenario")
async def task_hub_save_override_as_scenario(request: Request, task_id: int = Path(gt=0)):
    """Promote a task-local methodology override into a new reusable AgentScenario."""
    from app.services.ai.scenario import PlanLimitError
    from app.services.ai.scenario_schema import ScenarioSchemaError
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.task_execution_plans import execution_plan_service

    form = await request.form()
    _form_checked(request, form)
    embedded = _is_embedded(request, form)
    raw_ver = (form.get("expected_version") or "").strip()
    expected_version = int(raw_ver) if raw_ver.isdigit() else None
    custom_name = (form.get("scenario_name") or "").strip() or None

    try:
        res = await execution_plan_service.save_override_as_new_scenario(
            task_id,
            name=custom_name,
            expected_version=expected_version,
        )
    except PermissionError:
        raise HTTPException(403, "Scenario creation denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except PlannerConflict:
        add_flash(request, "warning", "Задача изменилась. Обновите карточку и повторите действие.")
        return _task_redirect(task_id, embedded=embedded, edit=True)
    except (ExecutionPlanError, PlanLimitError, ScenarioSchemaError) as err:
        add_flash(request, "error", str(err))
        return _task_redirect(task_id, embedded=embedded, edit=True)

    add_flash(
        request,
        "success",
        f"✓ Создан новый сценарий «{res['scenario_name']}» и привязан к задаче (версия v{res['revision']}).",
    )
    return _task_redirect(task_id, embedded=embedded, edit=True, saved=True)


@router.post("/tasks/{task_id:int}/revisions/{target_revision:int}/rollback")
async def task_hub_rollback_revision(
    request: Request,
    task_id: int = Path(gt=0),
    target_revision: int = Path(gt=0),
):
    """Non-destructively roll back a task plan & methodology to target_revision (appends vN+1)."""
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.task_execution_plans import execution_plan_service

    form = await request.form()
    _form_checked(request, form)
    embedded = _is_embedded(request, form)
    raw_ver = (form.get("expected_version") or "").strip()
    expected_version = int(raw_ver) if raw_ver.isdigit() else None

    try:
        res = await execution_plan_service.rollback_revision(
            task_id,
            target_revision,
            expected_version=expected_version,
            source="rollback",
        )
    except PermissionError:
        raise HTTPException(403, "Task update denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except PlannerConflict:
        add_flash(request, "warning", "Задача изменилась. Обновите карточку и повторите откат.")
        return _task_redirect(task_id, embedded=embedded, edit=True)
    except ExecutionPlanError as err:
        code = str(err)
        if code in {"scenario_unavailable", "resource_unavailable"}:
            add_flash(request, "error", "Нельзя откатить версию: привязанный сценарий или источник больше не активен.")
        elif code in {"model_not_accessible_to_payer", "model_not_in_plan", "model_unavailable"}:
            add_flash(request, "error", "Нельзя откатить версию: модель из выбранной ревизии больше недоступна.")
        else:
            add_flash(request, "error", "Не удалось выполнить откат к выбранной версии.")
        return _task_redirect(task_id, embedded=embedded, edit=True)

    add_flash(
        request,
        "success",
        f"✓ Опубликована версия v{res['revision']} (откат к v{res['rolled_back_from']}).",
    )
    return _task_redirect(task_id, embedded=embedded, edit=True, saved=True)


@router.post("/tasks/{task_id}/{operation}/preview")
async def task_hub_closure_preview(
    request: Request,
    task_id: int = Path(gt=0),
    operation: Literal["close", "reopen"] = "close",
    reactivate_schedule: str = Form(""),
):
    form = await request.form()
    _form_checked(request, form)
    from app.services.commands.task_closure import task_closure_service

    reactivate = reactivate_schedule == "yes"
    try:
        preview = await task_closure_service.preview(task_id, operation=operation, reactivate_schedule=reactivate)
    except PermissionError:
        raise HTTPException(403, "Task closure denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except (PlannerConflict, ValueError):
        raise HTTPException(409, "Задача изменилась; обновите страницу") from None
    effects = preview.effects
    closing = operation == "close"
    return _confirm_page(
        request,
        task_id,
        "reopen" if not closing else "close",
        "Закрыть задачу?" if closing else "Открыть задачу заново?",
        (
            "Закрытие подтверждает, что работа выполнена."
            if closing
            else "Задача вернётся в работу; расписание включается только по вашему выбору."
        ),
        {
            "Новый статус": effects.target_status,
            "Расписаний": effects.schedules,
            "Активных расписаний": effects.enabled_schedules,
            "Будет создана следующая задача": effects.creates_occurrence,
            "Расписание будет включено": effects.reactivates_schedule,
        },
        f"/tasks/{task_id}/{operation}",
        preview.confirmation,
        "Закрыть задачу" if closing else "Открыть заново",
        reactivate=reactivate if not closing else False,
        embedded_editor=_is_embedded(request, form),
    )


@router.post("/tasks/{task_id}/{operation}")
async def task_hub_closure_confirm(
    request: Request,
    task_id: int = Path(gt=0),
    operation: Literal["close", "reopen"] = "close",
    confirmation: str = Form(...),
    reactivate_schedule: str = Form(""),
    confirm: str = Form(""),
):
    form = await request.form()
    _form_checked(request, form)
    if confirm != "yes":
        raise HTTPException(422, "Подтвердите действие")
    from app.services.commands.task_closure import task_closure_service

    try:
        await task_closure_service.confirm(
            task_id,
            operation=operation,
            reactivate_schedule=reactivate_schedule == "yes",
            confirmation=confirmation,
        )
    except PermissionError:
        raise HTTPException(403, "Task closure denied") from None
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except (PlannerConflict, ValueError):
        raise HTTPException(409, "Подтверждение устарело; повторите действие") from None
    add_flash(request, "success", "✓ Задача закрыта" if operation == "close" else "✓ Задача открыта заново")
    return _task_redirect(task_id, embedded=_is_embedded(request, form), saved=True)


@router.post("/tasks/{task_id}/runs/{run_id}/cancel")
async def task_run_cancel(request: Request, task_id: int = Path(gt=0), run_id: int = Path(gt=0)):
    form = await request.form()
    try:
        _form_checked(request, form)
    except HTTPException:
        if _wants_json(request):
            return JSONResponse(_run_error("invalid_form", task_id), status_code=403)
        raise
    from app.services.task_run_admission import TaskRunAdmissionError, task_run_service

    try:
        run = await task_run_service.cancel_run(task_id, run_id)
    except PermissionError as error:
        if _wants_json(request):
            return JSONResponse(_run_error(_error_code(error, "task_run_denied"), task_id), status_code=403)
        raise HTTPException(403, "Run cancel denied") from None
    except PlannerUnavailable:
        if _wants_json(request):
            return JSONResponse(_run_error("task_unavailable", task_id), status_code=404)
        raise HTTPException(404, "Task unavailable") from None
    except (PlannerConflict, TaskRunAdmissionError, ValueError) as error:
        code = _error_code(error, "run_unavailable")
        if _wants_json(request):
            return JSONResponse(_run_error(code, task_id), status_code=409)
        failure = _run_error(code, task_id)
        add_flash(
            request, "error", " ".join(part for part in (failure["title"], failure["message"], failure["hint"]) if part)
        )
        return _task_redirect(task_id, embedded=_is_embedded(request, form))
    if _wants_json(request):
        return JSONResponse(
            {
                "ok": True,
                "run_id": run.run_id,
                "status": run.status,
                "status_label": "Отменён",
                "terminal": True,
                "status_url": f"/web/tasks/{task_id}/runs/{run.run_id}/status",
                "task_url": f"/web/tasks/{task_id}",
            }
        )
    add_flash(request, "success", "Запуск остановлен")
    return _task_redirect(task_id, embedded=_is_embedded(request, form))


@router.get("/tasks/{task_id}/run-history", response_class=HTMLResponse)
async def task_run_history(request: Request, task_id: int = Path(gt=0)):
    from app.services.workspace.task_hub import run_history

    try:
        receipts = await run_history(task_id)
    except PermissionError:
        raise HTTPException(403, "Task unavailable") from None
    except (PlannerUnavailable, ValueError):
        raise HTTPException(404, "Task unavailable") from None
    return render(request, "web/_task_run_history.html", receipts=receipts, task_id=task_id)


@router.get("/tasks/{task_id}/runs/{run_id}/status")
async def task_run_status(request: Request, task_id: int = Path(gt=0), run_id: int = Path(gt=0)):
    """Poll one run for the launch modal; the same visibility gate as its card."""
    from app.services.workspace.task_hub import run_status
    from app.web.deps import templates
    from app.web.task_progress import combined_run_progress

    try:
        view = await run_status(task_id, run_id)
    except PermissionError:
        raise HTTPException(403, "Task unavailable") from None
    except (PlannerUnavailable, ValueError):
        raise HTTPException(404, "Run unavailable") from None
    html = templates.get_template("web/_task_run_live.html").render(
        receipt=view["receipt"],
        outcome=view["outcome"],
        task_title=view["task_title"],
        csrf=csrf_token(request) if (view["receipt"].get("search") or {}).get("skip") else "",
        _tz=request_timezone(request),
    )
    outcome = view["outcome"]
    return JSONResponse(
        {
            "ok": True,
            "run_id": view["run_id"],
            "title": f"Запуск №{view['run_id']}",
            "status": view["status"],
            "status_label": view["receipt"]["status_label"],
            "terminal": view["terminal"],
            "can_cancel": bool(view.get("can_cancel", False)),
            "cancel_url": view.get("cancel_url") or f"/web/tasks/{task_id}/runs/{run_id}/cancel",
            "tone": outcome["tone"],
            "outcome_title": outcome["title"],
            **{key: outcome[key] for key in ("auth_provider", "auth_url", "auth_label") if key in outcome},
            "outcome_message": " ".join(part for part in (outcome["message"], outcome["hint"]) if part),
            "task_url": view["task_url"],
            "combined_progress": combined_run_progress(view["receipt"]),
            "search_action": bool((view["receipt"].get("search") or {}).get("skip")),
            "html": html,
        }
    )


@router.post("/tasks/{task_id:int}/results/delete")
async def task_results_delete(request: Request, task_id: int = Path(gt=0)):
    from app.services.workspace.task_result_deletion import delete_task_results

    form = await request.form()
    _form_checked(request, form)
    if form.get("confirm") != "yes":
        raise HTTPException(400, "Deletion confirmation required")
    raw_item_id = (str(form.get("item_id") or "")).strip()
    item_id: int | None = None
    if raw_item_id:
        if not raw_item_id.isdigit() or int(raw_item_id) <= 0:
            raise HTTPException(400, "Invalid result item")
        item_id = int(raw_item_id)
    try:
        counts = await delete_task_results(task_id, str(form.get("kind", "")), item_id=item_id)
    except PermissionError:
        raise HTTPException(403, "Result deletion unavailable") from None
    except (PlannerUnavailable, ValueError):
        raise HTTPException(409, "Результаты нельзя удалить. Дождитесь завершения запусков и обновите окно.") from None
    if _wants_json(request):
        return JSONResponse(counts)
    add_flash(request, "success", "Результаты задачи удалены. Общие материалы сохранены для других задач.")
    if item_id is not None and form.get("kind") == "analysis" and form.get("return_to"):
        from app.web.analytics import _safe_analysis_results_return

        back = _safe_analysis_results_return(str(form["return_to"]))
        if back:
            return RedirectResponse(back, status_code=303)
    return RedirectResponse(f"/web/tasks/{task_id}/results", status_code=303)


@router.post("/tasks/{task_id:int}/commitment/reply-draft")
async def task_commitment_reply_draft(
    request: Request,
    task_id: int = Path(gt=0),
    body: str = Form(..., min_length=1, max_length=4000),
    subject: str = Form("", max_length=240),
    token: str = Form("", alias="_csrf"),
):
    """Create an Outbox reply draft for a commitment's source thread without sending (P22-T15)."""
    if not ensure_csrf(request, token):
        return JSONResponse({"ok": False, "error": "invalid_csrf"}, status_code=403)
    if not _can(request, "plannertask"):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)

    from app.core.database import async_session_maker
    from app.services.communications.commitments import (
        CommitmentError,
        CommitmentPermissionDenied,
        CommitmentSourceUnavailable,
        commitment_service,
    )
    from app.tasks.cron import resolve_tz

    timezone_name = resolve_tz(getattr(request.state, "tenant", None))
    try:
        async with async_session_maker() as session, session.begin():
            result = await commitment_service.open_reply_draft(
                session,
                task_id=task_id,
                body=body,
                subject=subject or None,
                timezone_name=timezone_name,
            )
    except (CommitmentPermissionDenied, PermissionError):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    except CommitmentSourceUnavailable:
        return JSONResponse({"ok": False, "error": "source_unavailable"}, status_code=404)
    except (CommitmentError, ValueError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)

    if _wants_json(request):
        return JSONResponse({"ok": True, "draft": result}, status_code=200)
    draft_obj = result.get("draft") if isinstance(result, dict) else None
    thread_id = (
        result.get("thread_id")
        if isinstance(result, dict) and result.get("thread_id")
        else (draft_obj.get("thread_id") if isinstance(draft_obj, dict) else None)
    )
    target = f"/web/communications?tab=outbox&thread_id={thread_id}" if thread_id else "/web/communications?tab=outbox"
    return RedirectResponse(url=target, status_code=303)


@router.post("/tasks/{task_id:int}/commitment/snooze")
async def task_commitment_snooze(
    request: Request,
    task_id: int = Path(gt=0),
    expected_version: int = Form(..., gt=0),
    snooze_until_date: str = Form("", max_length=40),
    snooze_until_at: str = Form("", max_length=64),
    snooze_preset: str = Form("", max_length=32),
    reminder_channel: str = Form("", max_length=32),
    token: str = Form("", alias="_csrf"),
):
    """Snooze a commitment task to a new confirmed deadline and reschedule its reminder (P22-T15)."""
    if not ensure_csrf(request, token):
        return JSONResponse({"ok": False, "error": "invalid_csrf"}, status_code=403)
    if not has_permission(get_current_user(), "plannertask", ActionType.UPDATE):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)

    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from app.core.database import async_session_maker
    from app.services.communications.commitments import (
        CommitmentDateConfirmationRequired,
        CommitmentError,
        commitment_service,
        parse_explicit_due,
    )
    from app.tasks.cron import resolve_tz

    timezone_name = resolve_tz(getattr(request.state, "tenant", None))
    preset = (snooze_preset or "").strip().lower()
    due_at = None
    due_date = None
    if preset in {"+1d", "+3d", "+7d"}:
        days = int(preset[1:-1])
        due_date = (datetime.now(ZoneInfo(timezone_name)) + timedelta(days=days)).date()
    else:
        raw_due = (snooze_until_at or snooze_until_date or "").strip()
        try:
            due_at, due_date, requires_confirmation = parse_explicit_due(raw_due, timezone_name=timezone_name)
        except CommitmentError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
        if requires_confirmation or (due_at is None and due_date is None):
            return JSONResponse({"ok": False, "error": "date_confirmation_required"}, status_code=422)

    try:
        async with async_session_maker() as session, session.begin():
            result = await commitment_service.snooze_commitment(
                session,
                task_id,
                expected_version=expected_version,
                snooze_until_at=due_at,
                snooze_until_date=due_date,
                timezone_name=timezone_name,
                reminder_channel=(reminder_channel or "").strip() or None,
            )
    except CommitmentDateConfirmationRequired:
        return JSONResponse({"ok": False, "error": "date_confirmation_required"}, status_code=422)
    except PermissionError:
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    except PlannerConflict:
        return JSONResponse({"ok": False, "error": "version_conflict"}, status_code=409)
    except PlannerUnavailable:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    except (CommitmentError, ValueError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)

    if _wants_json(request):
        return JSONResponse(
            {
                "ok": True,
                "state": result["state"],
                "state_label": result["state_label"],
                "task_id": task_id,
                "reminder": result["reminder"],
            },
            status_code=200,
        )
    return RedirectResponse(url=f"/web/tasks/{task_id}", status_code=303)
