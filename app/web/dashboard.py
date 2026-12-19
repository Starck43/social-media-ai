"""Read-only workspace overview: permitted results and upcoming schedules.

The pipeline strip shows data state only (staged items waiting, stored
analyses, job activity) — never KPI/aggregations or LLM calls on the home
request.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request

from app.models.analysis.ai_analytics import AIAnalytics
from app.models.collection.source import Source

from .deps import render, tenant_filter_context

router = APIRouter()


async def _recent_results(tenant_id: int | None, is_superuser: bool, show_sources: bool) -> list[dict]:
    """Existing analysis results only; callers must hold aianalytics.view."""
    if is_superuser:
        from app.core.tenant_context import tenant_scope

        with tenant_scope(bypass=True):
            return await _recent_results_in_scope(tenant_id, show_sources)
    return await _recent_results_in_scope(tenant_id, show_sources)


def _analysis_coverage_row(summary_data: dict, source_name: str | None, incomplete: bool, reasons: list[str]) -> dict:
    """One honest coverage bar: measured metric coverage, else the completeness marker.

    An unknown marker is never rendered as full coverage; the bar stays empty and
    says so. Only a measured ratio produces a percentage.
    """
    known = total = 0
    coverage = summary_data.get("metric_coverage") if isinstance(summary_data, dict) else None
    for info in (coverage or {}).values() if isinstance(coverage, dict) else ():
        if isinstance(info, dict) and isinstance(info.get("total"), int) and info["total"] > 0:
            total += info["total"]
            known += info["known"] if isinstance(info.get("known"), int) else 0
    label = source_name or "Источники"
    if total:
        percent = max(0, min(100, round(100 * known / total)))
        return {"label": label, "percent": percent, "state": "ok" if percent >= 100 else "partial", "note": ""}
    meta = (summary_data or {}).get("analysis_metadata") if isinstance(summary_data, dict) else None
    complete = meta.get("analysis_complete") if isinstance(meta, dict) else None
    if incomplete:
        return {
            "label": label,
            "percent": 100,
            "state": "none",
            "note": reasons[0] if reasons else "нет полного покрытия",
        }
    if complete is True:
        return {"label": label, "percent": 100, "state": "ok", "note": ""}
    return {"label": label, "percent": 0, "state": "unknown", "note": "покрытие не подтверждено"}


async def _recent_results_in_scope(tenant_id: int | None, show_sources: bool) -> list[dict]:
    from app.services.ai.analysis_render import render_analysis

    query = AIAnalytics.objects.filter()
    if tenant_id is not None:
        query = query.filter(tenant_id=tenant_id)
    if show_sources:
        query = query.select_related("source")
    rows = await query.order_by(AIAnalytics.created_at.desc(), AIAnalytics.id.desc()).limit(5)
    recent = []
    for analysis in rows:
        source_name = analysis.source.name if show_sources and analysis.source else None
        display = render_analysis(analysis.summary_data or {}, source_name=source_name)
        coverage = display["coverage"]
        recent.append(
            {
                "id": analysis.id,
                "kind": "analysis",
                "href": f"/analytics/{analysis.id}",
                "source_name": source_name,
                "created_at": analysis.created_at,
                "title": display["display_title"],
                "summary": (display["analysis_summary"] or "")[:220],
                "analysis_incomplete": coverage["incomplete"],
                "status_label": "Частично" if coverage["incomplete"] else "Успех",
                "status_tone": "warn" if coverage["incomplete"] else "ok",
                "coverage": [
                    _analysis_coverage_row(
                        analysis.summary_data or {}, source_name, coverage["incomplete"], coverage["reasons"]
                    )
                ],
                "period_label": None,
                "delivery_status": None,
            }
        )
    return recent


def _digest_delivery_evidence(run) -> dict:
    """Return delivery status plus ledger part counts without exposing destinations."""
    error = getattr(run, "error", None) or ""
    state = getattr(run, "delivery_state", None)
    if isinstance(state, dict):
        try:
            from app.services.digest.checkpoints import validate_checkpoint
            from app.services.digest.delivery_outcomes import summarize_delivery

            checkpoint = validate_checkpoint(state)
            if checkpoint["run_id"] != getattr(run, "id", None) or checkpoint["tenant_id"] != getattr(
                run, "tenant_id", None
            ):
                return {"status": "unknown", "sent": None, "total": None}
            if "partial_delivery_requires_review" in error:
                return {"status": "partial", "sent": None, "total": None}
            outcome = summarize_delivery(checkpoint)
            if outcome["pending_parts"] == outcome["total_parts"] and getattr(run, "status", None) == "pending":
                return {"status": "pending", "sent": outcome["sent_parts"], "total": outcome["total_parts"]}
            return {"status": outcome["status"], "sent": outcome["sent_parts"], "total": outcome["total_parts"]}
        except (KeyError, TypeError, ValueError):
            return {"status": "unknown", "sent": None, "total": None}

    if "partial_delivery_requires_review" in error:
        return {"status": "partial", "sent": None, "total": None}
    status = getattr(run, "status", None)
    return {
        "status": status if status in {"sent", "failed", "skipped", "pending"} else "unknown",
        "sent": None,
        "total": None,
    }


def _digest_delivery_status(run) -> str:
    """Return a safe summary of delivery evidence without exposing destinations."""
    return _digest_delivery_evidence(run)["status"]


def _digest_coverage_row(delivery: str, sent, total) -> dict:
    """Delivery coverage bar: measured parts when the ledger is readable, else the state."""
    if isinstance(sent, int) and isinstance(total, int) and total > 0:
        percent = max(0, min(100, round(100 * sent / total)))
        state = "ok" if percent >= 100 else ("none" if percent == 0 else "partial")
        return {"label": "Доставка", "percent": percent, "state": state, "note": f"{sent} из {total} частей"}
    if delivery == "sent":
        return {"label": "Доставка", "percent": 100, "state": "ok", "note": ""}
    if delivery == "failed":
        return {"label": "Доставка", "percent": 100, "state": "none", "note": "не доставлено"}
    if delivery == "blocked":
        return {"label": "Доставка", "percent": 100, "state": "none", "note": "заблокировано"}
    if delivery == "partial":
        return {"label": "Доставка", "percent": 100, "state": "none", "note": "частично"}
    return {"label": "Доставка", "percent": 0, "state": "unknown", "note": "доставка не подтверждена"}


async def _recent_digests_in_scope(tenant_id: int | None) -> list[dict]:
    from app.models.notifications.digest_run import DigestRun

    query = DigestRun.objects.filter()
    if tenant_id is not None:
        query = query.filter(tenant_id=tenant_id)
    rows = await query.order_by(DigestRun.created_at.desc(), DigestRun.id.desc()).limit(5)
    labels = {
        "sent": "Доставлен",
        "partial": "Доставлен частично",
        "uncertain": "Доставка не подтверждена",
        "blocked": "Доставка заблокирована",
        "failed": "Ошибка доставки",
        "skipped": "Пропущен",
        "pending": "Ожидает доставки",
        "unknown": "Статус доставки неизвестен",
    }
    tones = {
        "sent": "ok",
        "partial": "warn",
        "uncertain": "warn",
        "blocked": "bad",
        "failed": "bad",
        "skipped": "neutral",
        "pending": "neutral",
        "unknown": "warn",
    }
    results = []
    for run in rows:
        evidence = _digest_delivery_evidence(run)
        delivery = evidence["status"]
        results.append(
            {
                "id": run.id,
                "kind": "digest",
                "href": "/digests",
                "source_name": None,
                "created_at": run.created_at,
                "title": f"Дайджест за период {run.period_start:%d.%m.%Y} — {run.period_end:%d.%m.%Y}",
                "summary": (run.content or "")[:220],
                "analysis_incomplete": False,
                "status_label": labels[delivery],
                "status_tone": tones[delivery],
                "coverage": [_digest_coverage_row(delivery, evidence["sent"], evidence["total"])],
                "period_label": f"Период {run.period_start:%d.%m.%Y} — {run.period_end:%d.%m.%Y}",
                "delivery_status": labels[delivery],
            }
        )
    return results


async def _recent_digests(tenant_id: int | None, is_superuser: bool = False) -> list[dict]:
    if is_superuser:
        from app.core.tenant_context import tenant_scope

        with tenant_scope(bypass=True):
            return await _recent_digests_in_scope(tenant_id)
    return await _recent_digests_in_scope(tenant_id)


def _merge_result_feed(analyses: list[dict], digests: list[dict]) -> list[dict]:
    """Merge independently authorized, bounded result sets into one stable feed."""
    return sorted(
        (*analyses, *digests),
        key=lambda row: (row["created_at"], row["kind"], row["id"]),
        reverse=True,
    )[:5]


async def _recent_tasks(
    tenant_id: int | None,
    is_superuser: bool = False,
    filter_tenant_id: int | None = None,
    *,
    show_sources: bool = True,
):
    """Fetch the next three schedules that remain effectively runnable.

    Source based schedules are excluded before querying source state when the
    caller lacks source.view. The manager applies all other effective activity
    rules in SQL before its limit, so paused or stale rows cannot crowd out the
    actual next runs.
    """
    if tenant_id is None:
        return []

    from app.core.tenant_context import tenant_scope
    from app.models.managers.agent_task_manager import AgentTaskManager

    now = datetime.now(timezone.utc)
    with tenant_scope(tenant_id):
        tasks = await AgentTaskManager().upcoming_effective(now=now, include_source_based=show_sources, limit=3)
    return [
        {
            "id": task.id,
            "name": task.name,
            "next_run_at": task.next_run_at,
            "is_due": task.next_run_at <= now,
            "last_status": task.last_status,
        }
        for task in tasks
    ]


async def _effective_active_ids(recent_tasks) -> set[int]:
    """Task ids among `recent_tasks` that are effectively active.

    Groups the (possibly multi-tenant, superuser) batch by workspace so the
    "all active sources" fallback is resolved against the right tenant.
    """
    if not recent_tasks:
        return set()
    from app.core.tenant_context import tenant_scope
    from app.models.managers.agent_task_manager import AgentTaskManager

    mgr = AgentTaskManager()
    by_tenant: dict[int, list] = {}
    for t in recent_tasks:
        by_tenant.setdefault(t.tenant_id, []).append(t)

    effective: set[int] = set()
    for tid, tasks in by_tenant.items():
        with tenant_scope(tid):
            active = await mgr.get_workspace_active_source_ids()
        for t in tasks:
            if mgr._task_effectively_active(t, active):
                effective.add(t.id)
    return effective


# A path of "" is rejected by FastAPI when the router is included, so the index
# is registered as "/" only. Requests to "/app" (no slash) are redirected here
# by Starlette's redirect_slashes.
async def _pipeline(tenant_id: int | None, is_superuser: bool, offer: dict) -> dict | None:
    """Read each data component only with its own workspace view permission.

    Task/source permissions never imply collected-item, analysis or job access.
    Without a selected workspace there are no data reads, including global mode.
    """
    if not any(offer.get(key) for key in ("collected_items", "analytics", "jobs")):
        return None
    if tenant_id is None:
        return {"scope_all": True} if is_superuser else None

    pipeline = {"scope_all": False}
    if offer.get("collected_items"):
        from app.models.collection.collected_item import CollectedItem

        pipeline["staged"] = await CollectedItem.objects.filter(tenant_id=tenant_id).count()
    if offer.get("analytics"):
        pipeline["analyzed"] = await AIAnalytics.objects.filter(tenant_id=tenant_id).count()
    if offer.get("jobs"):
        from app.models.scheduling.job import Job

        # This is a bounded recent-active preview, never a queue total.
        pipeline["preview_limit"] = 3
        activity_labels = {
            "collect": "Сбор данных выполняется…",
            "analyze": "Анализ выполняется…",
            "digest": "Подготовка дайджеста выполняется…",
            "prune": "Очистка данных выполняется…",
            "learn": "Обучение выполняется…",
            "reflect": "Рефлексия выполняется…",
        }
        active_jobs = (
            await Job.objects.filter(tenant_id=tenant_id, status__in=["pending", "running"])
            .order_by(Job.created_at.desc(), Job.id.desc())
            .limit(pipeline["preview_limit"])
        )
        pipeline["running"] = [
            {"job_type": j.job_type, "label": activity_labels.get(j.job_type, "Задание выполняется…")}
            for j in active_jobs
            if getattr(j, "status", None) == "running"
        ]
        pipeline["queued_count"] = sum(1 for j in active_jobs if getattr(j, "status", None) == "pending")
        pipeline["job_count"] = len(active_jobs)
    return pipeline


def _offers(perms) -> dict[str, bool]:
    """What the dashboard may point at: a link only where the caller's level opens the page.

    Each entry is "may open the target page" (its section's view right) plus,
    for a call to create something, the right to create it — the section gate
    in `TenantUIMiddleware` would refuse the page anyway, the dashboard just
    does not lead there.
    """

    def can(model_name: str, *actions: str) -> bool:
        return perms is not None and all(perms.can(model_name, action) for action in actions)

    return {
        "sources": can("source", "view"),
        "add_source": can("source", "view", "create"),
        "add_scenario": can("agentscenario", "view", "create"),
        "tasks": can("agenttask", "view"),
        "add_task": can("plannertask", "view", "create"),
        "digests": can("digestrun", "view"),
        "analytics": can("aianalytics", "view"),
        "collected_items": can("collecteditem", "view"),
        "jobs": can("job", "view"),
    }


async def _needs_first_task(tenant_id: int, user) -> bool:
    """Only a confirmed absence of visible cards is evidence for onboarding."""
    from sqlalchemy import exists, select
    from sqlalchemy.exc import SQLAlchemyError

    from app.core.database import async_session_maker
    from app.core.permissions import get_current_user
    from app.core.tenant_context import current_tenant_id, is_bypass
    from app.models.planner import Task
    from app.services.planner.canonical_tasks import task_service
    from app.types import ActionType

    actor_id = getattr(user, "id", None)
    if (
        type(tenant_id) is not int
        or tenant_id <= 0
        or is_bypass()
        or current_tenant_id() != tenant_id
        or type(actor_id) is not int
        or actor_id <= 0
        or getattr(get_current_user(), "id", None) != actor_id
    ):
        return False

    try:
        async with async_session_maker() as session, session.begin():
            identity = await task_service.action_actor(session, ActionType.VIEW)
            if not task_service.action_allowed(identity, ActionType.CREATE):
                return False
            visible = exists().where(Task.tenant_id == tenant_id, task_service.visibility(actor_id, identity[2]))
            return await session.scalar(select(visible)) is False
    except (SQLAlchemyError, OSError):  # Includes PermissionError when membership is no longer valid.
        return False


def _home_has_content(today: dict | None, recent_results: list[dict], recent_tasks: list[dict], pipeline) -> bool:
    """True when the home page already shows something worth reading.

    The brief card always carries a roll-up line, so it never counts as content on
    its own: the empty-state chat entry belongs to a workspace without results,
    tasks or actionable items.
    """
    if recent_results or recent_tasks:
        return True
    for section in (today or {}).get("sections") or []:
        if section.get("key") in {"brief", "recent_results"}:
            continue
        if section.get("items"):
            return True
    if isinstance(pipeline, dict) and not pipeline.get("scope_all"):
        if pipeline.get("staged") or pipeline.get("analyzed") or pipeline.get("running"):
            return True
    return False


async def _today_projection_for_request(
    request: Request,
    tenant_id: int | None,
    user,
    perms,
    recent_results: list[dict],
) -> dict:
    from app.services.workspace.today import (
        TodayProjection,
        get_actor_item_states,
        normalize_scope,
    )

    query_params = getattr(request, "query_params", None) or {}
    session = getattr(request, "session", None)
    user_id = getattr(user, "id", None) if user is not None else None

    scope = normalize_scope(query_params.get("scope"))
    show_dismissed = str(query_params.get("show_dismissed") or "") == "1"
    actor_states = get_actor_item_states(
        user_id,
        tenant_id,
        session=session if isinstance(session, dict) else None,
    )
    repository = getattr(getattr(request, "state", None), "today_repository", None)
    tenant_obj = getattr(getattr(request, "state", None), "tenant", None)
    tz_name = (
        getattr(tenant_obj, "timezone", None)
        or getattr(getattr(request, "state", None), "_tenant_tz", None)
        or "Europe/Moscow"
    )
    projection = TodayProjection(
        workspace_id=tenant_id,
        user_id=user_id,
        perms=perms,
        scope=scope,
        repository=repository,
        actor_states=actor_states,
        include_dismissed=show_dismissed,
        tz=tz_name,
    )
    snapshot = await projection.snapshot(merged_results=recent_results)
    return {"today": snapshot}


async def _recent_runs_24h(offer: dict) -> list[dict]:
    """Rolling 24-hour canonical task runs (P22-T18); fails closed to empty list when unavailable."""
    if not offer.get("tasks"):
        return []
    try:
        from app.services.workspace.task_run_window import grouped_run_window

        page = await grouped_run_window(hours=24, limit=6)
        items = page.get("items") if isinstance(page, dict) else None
        return list(items) if isinstance(items, list) else []
    except Exception:
        return []


def _format_russian_date(tz_name: str) -> str:
    """Server-side formatted Russian date in workspace-local timezone (no client clock math)."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    weekdays = (
        "понедельник",
        "вторник",
        "среда",
        "четверг",
        "пятница",
        "суббота",
        "воскресенье",
    )
    months = (
        "января",
        "февраля",
        "марта",
        "апреля",
        "мая",
        "июня",
        "июля",
        "августа",
        "сентября",
        "октября",
        "ноября",
        "декабря",
    )
    try:
        zone = ZoneInfo(tz_name or "Europe/Moscow")
    except (ZoneInfoNotFoundError, ValueError):
        zone = timezone.utc
    local_today = datetime.now(zone).date()
    return f"{weekdays[local_today.weekday()]}, {local_today.day} {months[local_today.month - 1]} {local_today.year} г."


@router.get("/")
async def dashboard(request: Request):
    tenant_id = getattr(request.state, "tenant_id", None)
    user = getattr(request.state, "web_user", None)
    is_superuser = False

    filter_tenant_id = None
    tenants = []
    if is_superuser:
        filter_tenant_id, tenants = await tenant_filter_context(request, is_superuser)

    perms = getattr(request.state, "web_perms", None)
    offer = _offers(perms)
    analyses = (
        await _recent_results(filter_tenant_id if is_superuser else tenant_id, is_superuser, offer["sources"])
        if offer["analytics"]
        else []
    )
    digests = (
        await _recent_digests(filter_tenant_id if is_superuser else tenant_id, is_superuser) if offer["digests"] else []
    )
    recent_results = _merge_result_feed(analyses, digests)
    recent_tasks = (
        await _recent_tasks(tenant_id, is_superuser, filter_tenant_id, show_sources=offer["sources"])
        if offer["tasks"]
        else []
    )
    recent_runs_24h = await _recent_runs_24h(offer)

    pipeline = await _pipeline(filter_tenant_id if is_superuser else tenant_id, is_superuser, offer)

    # A single first-value step, never a permanent command panel. Only query a
    # model when the caller can both view and create it in the active workspace.
    next_step = None
    if not is_superuser and tenant_id is not None:
        if offer["add_source"] and await Source.objects.filter(tenant_id=tenant_id).count() == 0:
            next_step = {"label": "Подключите первый источник", "href": "/sources"}
        elif offer["add_task"] and await _needs_first_task(tenant_id, user):
            next_step = {"label": "Настройте первую задачу", "href": "/web/tasks"}

    extra_context = {}
    helper = globals().get("_today_projection_for_request")
    if callable(helper):
        outcome = await helper(request, filter_tenant_id if is_superuser else tenant_id, user, perms, recent_results)
        if isinstance(outcome, dict) and "redirect" in outcome:
            return outcome["redirect"]
        if isinstance(outcome, dict):
            extra_context.update(outcome)

    from app.services.workspace.today import build_today_dock_context

    tenant_obj = getattr(getattr(request, "state", None), "tenant", None)
    tz_name = (
        getattr(tenant_obj, "timezone", None)
        or getattr(getattr(request, "state", None), "_tenant_tz", None)
        or "Europe/Moscow"
    )
    today_dock = build_today_dock_context(extra_context.get("today"), recent_runs_24h)
    if next_step:
        from app.web.section_services import section_service_context

        extra_context.update(await section_service_context(request, "dashboard"))

    return render(
        request,
        "web/dashboard.html",
        section="dashboard",
        recent_results=recent_results,
        recent_runs_24h=recent_runs_24h,
        recent_tasks=recent_tasks,
        source_schedule_status_unknown=bool(offer["tasks"] and not offer["sources"]),
        pipeline=pipeline,
        is_superuser=is_superuser,
        tenants=tenants,
        filter_tenant_id=filter_tenant_id,
        offer=offer,
        next_step=next_step,
        can_open_chat=bool(getattr(perms, "can_open_chat", False)),
        home_has_content=_home_has_content(extra_context.get("today"), recent_results, recent_tasks, pipeline),
        today_date_label=_format_russian_date(tz_name),
        today_dock=today_dock,
        **extra_context,
    )


@router.post("/today/item-state")
async def today_item_state(request: Request):
    """Per-actor seen/snooze/dismiss state for Today items without copying module rows."""
    from fastapi.responses import JSONResponse, RedirectResponse

    from app.services.workspace.today import normalize_scope, record_actor_item_state
    from app.web.deps import ensure_csrf

    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    if user is None or not getattr(user, "is_active", False) or tenant_id is None:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)

    form = await request.form()
    token = str(form.get("_csrf") or "")
    if not ensure_csrf(request, token):
        return JSONResponse({"ok": False, "error": "invalid_csrf"}, status_code=403)

    item_key = str(form.get("item_key") or "").strip()
    operation = str(form.get("operation") or "").strip().lower()
    scope = normalize_scope(str(form.get("scope") or "mine"))
    raw_snooze = str(form.get("snooze_minutes") or "240").strip()
    snooze_minutes = int(raw_snooze) if raw_snooze.isdecimal() else 240

    try:
        entry = record_actor_item_state(
            getattr(user, "id", None),
            tenant_id,
            item_key,
            operation,
            snooze_minutes=snooze_minutes,
            session=getattr(request, "session", None) if isinstance(getattr(request, "session", None), dict) else None,
        )
    except PermissionError:
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid_item_state"}, status_code=422)

    accept = (request.headers.get("accept") or "").lower()
    if "application/json" in accept or request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JSONResponse({"ok": True, "item_state": entry}, headers={"Cache-Control": "no-store"})
    return RedirectResponse(f"/?view=today&scope={scope}", status_code=303)
