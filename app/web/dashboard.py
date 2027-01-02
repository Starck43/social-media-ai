"""Read-only workspace overview: permitted results and upcoming schedules.

The pipeline strip shows data state only (staged items waiting, stored
analyses, job activity) — never KPI/aggregations or LLM calls on the home
request.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from functools import partial
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import APIRouter, Request
from sqlalchemy.exc import SQLAlchemyError

from app.models.analysis.ai_analytics import AIAnalytics
from app.models.collection.source import Source

from .deps import render, tenant_filter_context
from .workspace_preference import remember_workspace

logger = logging.getLogger(__name__)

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


async def _recent_tasks(tenant_id: int | None) -> list[dict]:
    """Only visible schedule metadata is needed for the home content check."""
    from sqlalchemy import and_, select

    from app.core.database import async_session_maker
    from app.core.tenant_context import current_tenant_id, is_bypass
    from app.models.planner import Task, TaskTrigger
    from app.services.planner.canonical_tasks import task_service
    from app.services.task_run_triggers import exhausted_schedule
    from app.services.workspace.task_queries import OPEN_STATUSES
    from app.types import ActionType

    if type(tenant_id) is not int or tenant_id <= 0 or is_bypass() or current_tenant_id() != tenant_id:
        return []
    async with async_session_maker() as session, session.begin():
        try:
            _, actor_id, role = await task_service.action_actor(session, ActionType.VIEW, member_channel="web")
        except PermissionError:
            return []
        rows = await session.execute(
            select(Task.id, TaskTrigger.next_due_at)
            .join(TaskTrigger, and_(TaskTrigger.tenant_id == Task.tenant_id, TaskTrigger.task_id == Task.id))
            .where(
                Task.tenant_id == tenant_id,
                task_service.visibility(actor_id, role),
                Task.status.in_(OPEN_STATUSES),
                Task.paused_at.is_(None),
                TaskTrigger.enabled.is_(True),
                ~exhausted_schedule(),
            )
            .order_by(TaskTrigger.next_due_at, Task.id)
            .limit(3)
        )
        return [{"id": task_id, "next_run_at": due} for task_id, due in rows]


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
        "tasks": can("plannertask", "view"),
        "add_task": can("plannertask", "view", "create"),
        "digests": can("digestrun", "view"),
        "analytics": can("aianalytics", "view"),
        "collected_items": can("collecteditem", "view"),
        "jobs": can("job", "view"),
    }


async def _needs_first_task(tenant_id: int, user) -> bool:
    """Only a confirmed absence of visible cards is evidence for onboarding."""
    from sqlalchemy import exists, select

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


async def _workspace_personal_connection_applies(
    platform: str, *, tenant_id: int, user, can_view_sources: bool, sources_empty: bool
) -> bool:
    """Require an actual selected-workspace binding before showing a personal VK warning."""
    # Legacy Telegram vault status cannot prove a bound workspace grant.
    # Verified workspace connection alerts use their own, independent provider.
    if platform != "vk" or sources_empty or not can_view_sources:
        return False
    from sqlalchemy import and_, or_

    from app.core.permissions import get_current_user
    from app.core.tenant_context import current_tenant_id, is_bypass
    from app.models.collection.platform import Platform
    from app.services.social.connections import source_connection_spec
    from app.services.social.owner import resolve_source_owner
    from app.types import PlatformType

    actor = getattr(user, "id", None)
    if (
        type(actor) is not int
        or actor <= 0
        or is_bypass()
        or current_tenant_id() != tenant_id
        or getattr(get_current_user(), "id", None) != actor
    ):
        return False
    owner = Source.params["token_owner"].as_string()
    mode = Source.params["mode"].as_string()
    source = await (
        Source.objects.filter(
            or_(owner == str(actor), and_(owner.is_(None), Source.owner_user_id == actor)),
            or_(mode.is_(None), mode != "push"),
            Source.platform.has(Platform.platform_type == PlatformType.VK),
            tenant_id=tenant_id,
            is_active=True,
        )
        .select_related("platform")
        .first()
    )
    return bool(source and source_connection_spec(source) and await resolve_source_owner(source) == actor)


def _home_has_content(today: dict | None, recent_results: list[dict], recent_tasks: list[dict], pipeline) -> bool:
    """Keep known work, including items hidden by the current view's personal filters."""
    if recent_results or recent_tasks:
        return True
    for section in (today or {}).get("sections") or []:
        if section.get("key") == "brief":
            continue
        if section.get("items") or section.get("hidden_count"):
            return True
        if any(((section.get("meta") or {}).get("agenda") or {}).values()):
            return True
    return bool(
        isinstance(pipeline, dict)
        and not pipeline.get("scope_all")
        and any(pipeline.get(key) for key in ("staged", "analyzed", "job_count", "running"))
    )


def _today_reads_complete(today: dict | None, tenant_id: int, user, task_state_unknown: bool) -> bool:
    if (
        not today
        or task_state_unknown
        or today.get("workspace_id") != tenant_id
        or today.get("user_id") != getattr(user, "id", None)
    ):
        return False
    by_key = today.get("by_key") or {}
    for key in ("brief", "today_plan", "decisions", "awaiting_reply", "attention"):
        section = by_key.get(key) or {}
        status = section.get("status")
        if status not in {"ok", "not_configured", "denied"} or (status == "ok" and section.get("reason")):
            return False
    return True


async def _today_projection_for_request(
    request: Request,
    tenant_id: int | None,
    user,
    perms,
    recent_results: list[dict],
    *,
    personal_connection_relevance=None,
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
    state_unknown = False
    if user_id and tenant_id and repository is None:
        # Canonical task state is durable. A session entry from an older build must
        # not override it or silently reappear after an expiry, restore or revocation.
        actor_states = {k: v for k, v in actor_states.items() if not k.startswith("plan:task:")}
        try:
            from app.services.workspace.today_task_state import read_task_states

            actor_states.update(await read_task_states(user_id, tenant_id))
        except PermissionError:
            pass
        except Exception:
            logger.warning("Today task states unavailable", exc_info=True)
            state_unknown = True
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
        personal_connection_relevance=personal_connection_relevance,
    )
    snapshot = await projection.snapshot(merged_results=recent_results)
    return {"today": snapshot, "task_state_unknown": state_unknown}


async def _recent_runs_24h(offer: dict) -> list[dict] | None:
    """Return None for an unavailable permitted read, not a proven empty window."""
    if not offer.get("tasks"):
        return []
    try:
        from app.services.workspace.task_run_window import grouped_run_window

        page = await grouped_run_window(hours=24, limit=6)
        items = page.get("items") if isinstance(page, dict) else None
        if isinstance(items, list):
            return items
        logger.warning("Today canonical run window returned no valid items collection")
    except Exception:
        logger.warning("Today canonical run window unavailable", exc_info=True)
    return None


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
    # The personal feed checks actual result readership per actor and workspace.
    # Do not mix unbounded legacy analytics with a false rolling-24-hour heading.
    recent_results = []
    feed_older = str((getattr(request, "query_params", None) or {}).get("older") or "") == "1"
    personal_feed = {"items": [], "status": "unavailable", "window_label": "", "has_older": False}
    other_priority = {"items": [], "partial": False}
    if user is not None and tenant_id is not None:
        try:
            from app.services.workspace.today_agenda import other_workspace_priorities

            other_priority = await other_workspace_priorities(request)
        except PermissionError:
            pass
        except Exception:
            other_priority["partial"] = True
            logger.warning("Other workspace priorities unavailable", exc_info=True)
        try:
            from app.services.workspace.today_feed import personal_fresh_feed

            personal_feed = await personal_fresh_feed(request, older=feed_older)
        except Exception:
            logger.warning("Today personal feed unavailable", exc_info=True)

    recent_tasks = await _recent_tasks(tenant_id) if offer["tasks"] else []
    recent_runs_24h = await _recent_runs_24h(offer)

    pipeline = await _pipeline(filter_tenant_id if is_superuser else tenant_id, is_superuser, offer)

    # A single first-value step, never a permanent command panel. Only query a
    # model when the caller can both view and create it in the active workspace.
    next_step = None
    sources_empty = False
    if not is_superuser and tenant_id is not None:
        if offer["add_source"]:
            try:
                count = await Source.objects.filter(tenant_id=tenant_id).count()
                sources_empty = type(count) is int and count == 0
            except (SQLAlchemyError, OSError):
                logger.warning("Today could not check whether the workspace has sources", exc_info=True)
        if sources_empty:
            next_step = {"label": "Подключите первый источник", "href": "/sources"}
        elif offer["add_task"] and await _needs_first_task(tenant_id, user):
            next_step = {"label": "Настройте первую задачу", "href": "/web/tasks"}

    extra_context = {}
    helper = globals().get("_today_projection_for_request")
    if callable(helper):
        outcome = await helper(
            request,
            filter_tenant_id if is_superuser else tenant_id,
            user,
            perms,
            recent_results,
            personal_connection_relevance=partial(
                _workspace_personal_connection_applies,
                tenant_id=tenant_id,
                user=user,
                can_view_sources=offer["sources"],
                sources_empty=sources_empty,
            ),
        )
        if isinstance(outcome, dict) and "redirect" in outcome:
            return outcome["redirect"]
        if isinstance(outcome, dict):
            extra_context.update(outcome)

    if user is not None and tenant_id is not None and perms and perms.can("contact", "update"):
        from app.services.contacts.decisions import review_context

        extra_context.update(await review_context())

    from app.services.workspace.today import build_today_dock_context

    tenant_obj = getattr(getattr(request, "state", None), "tenant", None)
    tz_name = (
        getattr(tenant_obj, "timezone", None)
        or getattr(getattr(request, "state", None), "_tenant_tz", None)
        or "Europe/Moscow"
    )
    today = extra_context.get("today")
    local_content = _home_has_content(today, recent_results, recent_tasks, pipeline) or bool(recent_runs_24h)
    start_here_only = (
        sources_empty
        and offer["add_task"]
        and not local_content
        and recent_runs_24h is not None
        and personal_feed.get("status") == "ok"
        and not any(row["workspace_id"] == tenant_id for row in personal_feed.get("items", []))
        and _today_reads_complete(today, tenant_id, user, extra_context.get("task_state_unknown", False))
        and await _needs_first_task(tenant_id, user)
    )
    from app.services.workspace.memory import (
        MEMORY_CATEGORY_META,
        can_manage_personal_memory,
        can_manage_team_memory,
        can_view_memory,
        list_memory_rules,
    )
    from app.services.workspace.morning_brief import synthesize_morning_brief

    effective_tenant_id = filter_tenant_id if is_superuser else tenant_id
    actor_user_id = getattr(user, "id", None) if user is not None else None
    memory_view_allowed = can_view_memory(perms) and effective_tenant_id is not None
    memory_rules = (
        await list_memory_rules(effective_tenant_id, actor_user_id)
        if memory_view_allowed
        else {"team": [], "personal": []}
    )
    workspace_memory = {
        "enabled": memory_view_allowed,
        "team": memory_rules["team"],
        "personal": memory_rules["personal"],
        "can_manage_team": can_manage_team_memory(perms) and effective_tenant_id is not None,
        "can_manage_personal": can_manage_personal_memory(actor_user_id, perms) and effective_tenant_id is not None,
        "categories": MEMORY_CATEGORY_META,
    }
    morning_brief = synthesize_morning_brief(
        today,
        team_rules=memory_rules["team"],
        personal_rules=memory_rules["personal"],
    )
    today_dock = build_today_dock_context(
        today,
        recent_runs_24h,
        morning_brief=morning_brief,
        memory_rules=memory_rules if memory_view_allowed else None,
    )
    open_task_create = False
    if start_here_only:
        from .nav import allows, section_of

        # Canonical schedule visibility does not imply access to the create subpage.
        create_section = section_of("/web/tasks/new")
        open_task_create = create_section is None or allows(create_section, perms)
        today_dock.update(
            title="Новая задача",
            summary="Подбор типа задачи, источников и расписания",
            suggestions=[
                {
                    "label": "Мониторинг соцсетей",
                    "prompt": "Помоги создать задачу мониторинга соцсетей: какие источники подключить и как настроить расписание? Пока ничего не запускай.",
                },
                {
                    "label": "Разбор почты и переписки",
                    "prompt": "Помоги настроить задачу разбора входящих писем и сообщений по важным контактам. Пока ничего не запускай.",
                },
                {
                    "label": "Поиск и обзор в интернете",
                    "prompt": "Помоги создать задачу веб-исследования по теме или ссылкам с регулярной сводкой. Пока ничего не запускай.",
                },
                {
                    "label": "Подобрать первую задачу",
                    "prompt": "Помоги выбрать первую задачу и источник для этого пространства. Ничего не запускай.",
                },
            ],
        )
    elif next_step:
        from app.web.section_services import section_service_context

        extra_context.update(await section_service_context(request, "dashboard"))

    return render(
        request,
        "web/dashboard.html",
        section="dashboard",
        recent_results=recent_results,
        recent_runs_24h=recent_runs_24h or [],
        recent_runs_unavailable=recent_runs_24h is None,
        recent_tasks=recent_tasks,
        pipeline=pipeline,
        is_superuser=is_superuser,
        tenants=tenants,
        filter_tenant_id=filter_tenant_id,
        offer=offer,
        next_step=next_step,
        start_here_only=start_here_only,
        open_task_create=open_task_create,
        can_open_chat=bool(getattr(perms, "can_open_chat", False)),
        home_has_content=bool(personal_feed.get("items")) or local_content,
        today_date_label=_format_russian_date(tz_name),
        today_dock=today_dock,
        run_key=uuid4().hex,
        personal_feed=personal_feed,
        other_priority=other_priority,
        feed_older=feed_older,
        morning_brief=morning_brief,
        workspace_memory=workspace_memory,
        **extra_context,
    )


def _today_return(form):
    """Keep view options when using the canonical authenticated home route."""
    from fastapi.responses import RedirectResponse

    from app.services.workspace.today import normalize_scope

    query = {"scope": normalize_scope(str(form.get("scope") or ""))}
    for key in ("show_dismissed", "older"):
        if form.get(key) == "1":
            query[key] = "1"
    return RedirectResponse(
        "/web/?" + urlencode(query), status_code=303, headers={"Cache-Control": "private, no-store"}
    )


@router.post("/today/item-state")
async def today_item_state(request: Request):
    """Per-actor seen/snooze/dismiss state for Today items without copying module rows."""
    from fastapi.responses import JSONResponse

    from app.services.planner.tasks import PlannerUnavailable
    from app.services.workspace.today import record_actor_item_state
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
    snooze_preset = str(form.get("snooze_preset") or "").strip().lower()
    if operation == "snooze" and snooze_preset == "tomorrow":
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        tenant_obj = getattr(getattr(request, "state", None), "tenant", None)
        tz_name = (
            getattr(tenant_obj, "timezone", None)
            or getattr(getattr(request, "state", None), "_tenant_tz", None)
            or "Europe/Moscow"
        )
        try:
            zone = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            zone = timezone.utc
        now_utc = datetime.now(timezone.utc)
        local_now = now_utc.astimezone(zone)
        tomorrow_morning = datetime(local_now.year, local_now.month, local_now.day, 9, 0, tzinfo=zone) + timedelta(
            days=1
        )
        snooze_minutes = max(
            5, min(int((tomorrow_morning.astimezone(timezone.utc) - now_utc).total_seconds() // 60), 10080)
        )
    else:
        raw_snooze = str(form.get("snooze_minutes") or "240").strip()
        snooze_minutes = int(raw_snooze) if raw_snooze.isdecimal() else 240

    try:
        from app.services.workspace.today_task_state import canonical_key, update_task_state

        task_id = canonical_key(item_key, tenant_id)
        if task_id is not None:
            entry = await update_task_state(user.id, tenant_id, task_id, operation, minutes=snooze_minutes)
        else:
            entry = record_actor_item_state(
                getattr(user, "id", None),
                tenant_id,
                item_key,
                operation,
                snooze_minutes=snooze_minutes,
                session=(
                    getattr(request, "session", None) if isinstance(getattr(request, "session", None), dict) else None
                ),
            )
    except PermissionError:
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid_item_state"}, status_code=422)

    except PlannerUnavailable:
        return JSONResponse({"ok": False, "error": "unavailable"}, status_code=404)
    except (SQLAlchemyError, ImportError):
        return JSONResponse({"ok": False, "error": "storage_unavailable"}, status_code=503)

    accept = (request.headers.get("accept") or "").lower()
    if "application/json" in accept or request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JSONResponse({"ok": True, "item_state": entry}, headers={"Cache-Control": "no-store"})
    return _today_return(form)


@router.post("/today/results/{workspace_id}/{run_id}/seen")
async def today_result_seen(request: Request, workspace_id: int, run_id: int):
    """A POST explicitly marks just one accessible terminal run for this viewer.

    The write rechecks actor, CSRF, active web membership, workspace, exact task
    and run material access. GET results views never record seen state.
    """
    from fastapi.responses import JSONResponse

    from app.web.deps import ensure_csrf

    headers = {"Cache-Control": "private, no-store"}
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest" or "application/json" in (
        request.headers.get("accept") or ""
    )
    form = await request.form()
    user = getattr(request.state, "web_user", None)
    if user is None or not getattr(user, "is_active", False) or not ensure_csrf(request, str(form.get("_csrf") or "")):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403, headers=headers)
    raw_task = str(form.get("task_id") or "")
    if (
        not raw_task.isascii()
        or not raw_task.isdecimal()
        or len(raw_task) > 18
        or not (0 < workspace_id < 2**63 and 0 < run_id < 2**63 and 0 < int(raw_task) < 2**63)
    ):
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404, headers=headers)
    task_id = int(raw_task)
    try:
        from app.services.workspace.today_feed import mark_result_seen

        saved = await mark_result_seen(request, workspace_id, run_id, task_id=task_id)
    except (SQLAlchemyError, ImportError):
        return JSONResponse({"ok": False, "error": "storage_unavailable"}, status_code=503, headers=headers)
    if not saved:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404, headers=headers)
    if is_ajax:
        return JSONResponse({"ok": True, "run_id": run_id, "task_id": task_id}, headers=headers)
    return _today_return(form)


@router.post("/today/tasks/{workspace_id}/{task_id}/open")
async def today_open_other_task(request: Request, workspace_id: int, task_id: int):
    """Only this explicit POST can switch an active workspace from a task link."""
    from fastapi.responses import JSONResponse, RedirectResponse

    from app.services.workspace.today_agenda import may_open_task
    from app.web.deps import ensure_csrf

    form = await request.form()
    user = getattr(request.state, "web_user", None)
    if user is None or not getattr(user, "is_active", False) or not ensure_csrf(request, str(form.get("_csrf") or "")):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if not (0 < workspace_id < 2**63 and 0 < task_id < 2**63):
        return JSONResponse({"error": "not_found"}, status_code=404)
    result_id = None
    if form.get("destination") == "results":
        raw = str(form.get("run_id") or "")
        if not raw.isascii() or not raw.isdecimal() or len(raw) > 10 or not 0 < int(raw) < 2**31:
            return JSONResponse({"error": "not_found"}, status_code=404)
        result_id = int(raw)
    try:
        allowed = await may_open_task(request, workspace_id, task_id, result_id=result_id)
    except (SQLAlchemyError, ImportError):
        return JSONResponse({"error": "storage_unavailable"}, status_code=503)
    if not allowed:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    # Only allow these two fixed, re-authorizing project routes. No redirect input or automatic POST.
    # Seen state is recorded only by an explicit POST after the authorized results view loads.
    suffix = f"/results?run_id={result_id}" if result_id is not None else ""
    response = RedirectResponse(
        f"/web/tasks/{task_id}{suffix}", status_code=303, headers={"Cache-Control": "private, no-store"}
    )
    return remember_workspace(request, response, user.id, workspace_id)


def _is_ajax_request(request: Request) -> bool:
    accept = (request.headers.get("accept") or "").lower()
    return "application/json" in accept or request.headers.get("x-requested-with") == "XMLHttpRequest"


def _parse_bool_flag(value: Any, default: bool = True) -> bool:
    raw = str(value if value is not None else "").strip().lower()
    if raw in {"1", "true", "on", "yes"}:
        return True
    if raw in {"0", "false", "off", "no"}:
        return False
    return default


@router.post("/today/memory")
async def today_memory_create(request: Request):
    """Create a team or personal WorkspaceMemoryRule with strict RBAC and CSRF checks."""
    from fastapi.responses import JSONResponse

    from app.services.workspace.memory import create_memory_rule
    from app.web.deps import ensure_csrf

    headers = {"Cache-Control": "private, no-store"}
    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    perms = getattr(request.state, "web_perms", None)
    if user is None or not getattr(user, "is_active", False) or tenant_id is None:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401, headers=headers)

    form = await request.form()
    if not ensure_csrf(request, str(form.get("_csrf") or "")):
        return JSONResponse({"ok": False, "error": "invalid_csrf"}, status_code=403, headers=headers)

    visibility = str(form.get("visibility") or "team").strip().lower()
    category = str(form.get("category") or "general").strip().lower()
    rule_text = str(form.get("rule_text") or "")
    is_active = _parse_bool_flag(form.get("is_active"), default=True)

    try:
        rule = await create_memory_rule(
            tenant_id,
            user.id,
            visibility=visibility,
            category=category,
            rule_text=rule_text,
            is_active=is_active,
            perms=perms,
        )
    except PermissionError:
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403, headers=headers)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": "validation_error", "message": str(exc)}, status_code=422, headers=headers)
    except SQLAlchemyError:
        return JSONResponse({"ok": False, "error": "storage_unavailable"}, status_code=503, headers=headers)

    if _is_ajax_request(request):
        return JSONResponse({"ok": True, "rule": rule}, status_code=201, headers=headers)
    return _today_return(form)


@router.post("/today/memory/{rule_id}")
async def today_memory_update(request: Request, rule_id: int):
    """Edit text/category or toggle is_active on an accessible WorkspaceMemoryRule."""
    from fastapi.responses import JSONResponse

    from app.services.workspace.memory import update_memory_rule
    from app.web.deps import ensure_csrf

    headers = {"Cache-Control": "private, no-store"}
    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    perms = getattr(request.state, "web_perms", None)
    if user is None or not getattr(user, "is_active", False) or tenant_id is None:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401, headers=headers)

    form = await request.form()
    if not ensure_csrf(request, str(form.get("_csrf") or "")):
        return JSONResponse({"ok": False, "error": "invalid_csrf"}, status_code=403, headers=headers)

    if not (0 < rule_id < 2**31):
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404, headers=headers)

    category = str(form.get("category")).strip().lower() if "category" in form and form.get("category") else None
    rule_text = str(form.get("rule_text")) if "rule_text" in form and form.get("rule_text") is not None else None
    is_active = _parse_bool_flag(form.get("is_active"), default=False) if "is_active_present" in form or "is_active" in form else None

    try:
        rule = await update_memory_rule(
            tenant_id,
            user.id,
            rule_id,
            category=category,
            rule_text=rule_text,
            is_active=is_active,
            perms=perms,
        )
    except PermissionError:
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403, headers=headers)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": "validation_error", "message": str(exc)}, status_code=422, headers=headers)
    except SQLAlchemyError:
        return JSONResponse({"ok": False, "error": "storage_unavailable"}, status_code=503, headers=headers)

    if rule is None:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404, headers=headers)
    if _is_ajax_request(request):
        return JSONResponse({"ok": True, "rule": rule}, headers=headers)
    return _today_return(form)


@router.post("/today/memory/{rule_id}/delete")
async def today_memory_delete(request: Request, rule_id: int):
    """Delete an accessible WorkspaceMemoryRule (confirmed via ui-confirm in UI)."""
    from fastapi.responses import JSONResponse

    from app.services.workspace.memory import delete_memory_rule
    from app.web.deps import ensure_csrf

    headers = {"Cache-Control": "private, no-store"}
    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    perms = getattr(request.state, "web_perms", None)
    if user is None or not getattr(user, "is_active", False) or tenant_id is None:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401, headers=headers)

    form = await request.form()
    if not ensure_csrf(request, str(form.get("_csrf") or "")):
        return JSONResponse({"ok": False, "error": "invalid_csrf"}, status_code=403, headers=headers)

    if not (0 < rule_id < 2**31):
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404, headers=headers)

    try:
        deleted = await delete_memory_rule(tenant_id, user.id, rule_id, perms=perms)
    except PermissionError:
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403, headers=headers)
    except SQLAlchemyError:
        return JSONResponse({"ok": False, "error": "storage_unavailable"}, status_code=503, headers=headers)

    if not deleted:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404, headers=headers)
    if _is_ajax_request(request):
        return JSONResponse({"ok": True, "deleted_id": rule_id}, headers=headers)
    return _today_return(form)


@router.post("/today/brief-draft-audit")
async def today_brief_draft_audit(request: Request):
    """Record inline HITL draft edits with diff before explicit confirmation (never auto-sends)."""
    from fastapi.responses import JSONResponse

    from app.services.workspace.morning_brief import record_inline_draft_edit
    from app.web.deps import ensure_csrf

    headers = {"Cache-Control": "private, no-store"}
    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    if user is None or not getattr(user, "is_active", False) or tenant_id is None:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401, headers=headers)

    form = await request.form()
    if not ensure_csrf(request, str(form.get("_csrf") or "")):
        return JSONResponse({"ok": False, "error": "invalid_csrf"}, status_code=403, headers=headers)

    item_key = str(form.get("item_key") or "").strip()
    original_draft = str(form.get("original_draft") or "")
    edited_draft = str(form.get("edited_draft") or "")

    try:
        audit = record_inline_draft_edit(
            tenant_id=tenant_id,
            actor_user_id=user.id,
            item_key=item_key,
            original_draft=original_draft,
            edited_draft=edited_draft,
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": "validation_error", "message": str(exc)}, status_code=422, headers=headers)

    return JSONResponse({"ok": True, "audit": audit}, headers=headers)
