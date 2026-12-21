"""Task-scoped subscription controls; delivery stays in the background worker."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Annotated, Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models import DigestSubscription, DigestSubscriptionBatch, Job, Tenant, TenantChannel
from app.models.notifications.digest_run import DigestRun
from app.models.planner import Task, TaskRun
from app.services.digest import delivery_status, subscriptions
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_execution_plans import _permits
from app.services.task_run_results import visible_artifacts
from app.tasks.cron import resolve_tz
from app.types import ActionType

from .deps import add_flash, ensure_csrf, guard_web, perms_can, render, request_timezone

router = APIRouter(prefix="/digests")

PERIODS = (("day", "День"), ("week", "Неделя"), ("month", "Месяц"))

# Enough runs to spot a broken schedule, short enough that the page stays a
# status screen rather than a log viewer.
HISTORY_LIMIT = 40


def valid_period(raw: str | None, default: str = "day") -> str:
    """A known period name — anything else falls back to the default."""
    return raw if raw in dict(PERIODS) else default


@router.get("")
@router.get("/")
async def digests_list(request: Request):
    """History of digest runs plus the manual-send panel."""
    return await _page(request)


@router.get("/preview")
async def digest_preview(request: Request, subscription_id: int):
    """Saved task analyses only, without LLM or transport."""
    async with async_session_maker() as session:
        identity, subscription = await _subscription(session, subscription_id)
        rows = await subscriptions._analyses(session, subscription, identity, datetime.now(timezone.utc))
        pending = await session.scalar(
            select(DigestSubscriptionBatch)
            .where(
                DigestSubscriptionBatch.tenant_id == identity[0],
                DigestSubscriptionBatch.subscription_id == subscription.id,
                DigestSubscriptionBatch.status.in_(("pending", "failed")),
            )
            .order_by(DigestSubscriptionBatch.id)
            .limit(1)
        )
        if pending is not None:
            if not set(pending.analysis_ids).issubset({row.id for row in rows}):
                raise HTTPException(403, "Delivery evidence unavailable")
            rows = [row for row in rows if row.id in pending.analysis_ids]
        import json

        text = (
            "\n\n".join(f"Анализ #{row.id}\n{json.dumps(row.summary_data, ensure_ascii=False)}" for row in rows)
            or "Нет новых доступных анализов для отправки."
        )
    return await _page(request, preview_text=text)


def _brief_timezone(raw: str | None):
    from fastapi import HTTPException

    if raw is None or raw == "":
        return None
    try:
        if len(raw) > 64:
            raise ValueError("zone too long")
        ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(400, "Invalid timezone") from None
    return raw


def _brief_fixed_window(start, end, days):
    from fastapi import HTTPException

    if start is None and end is None:
        return {}
    if type(start) is not date or type(end) is not date or start > end or (end - start).days != days - 1:
        raise HTTPException(400, "Invalid report window")
    return {"report_start": start, "report_end": end}


@router.get("/morning")
async def morning_brief_preview(
    request: Request,
    days: int = 1,
    tz: str | None = None,
    start: date | None = None,
    end: date | None = None,
    brief_token: str | None = None,
    brief_id: int | None = None,
):
    """Actor-scoped deterministic preview; no paid ranking or external send."""
    from fastapi import HTTPException

    from app.services.social.morning_brief import preview

    if days not in range(1, 32):
        raise HTTPException(400, "Invalid report window")
    actor = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    if actor is None or tenant_id is None:
        raise HTTPException(403, "Workspace and actor required")
    historical = brief_token is not None or brief_id is not None
    if historical:
        from app.services.social.brief_history import delivered_window

        try:
            window = await delivered_window(tenant_id, actor.id, notification_id=brief_id, token=brief_token)
        except PermissionError:
            raise HTTPException(403, "Social brief unavailable") from None
        # Retain legacy deep-link shape but do not use unsigned overrides.
        query = request.query_params
        if any(len(query.getlist(key)) > 1 for key in ("brief_token", "brief_id")) or any(
            key in query and query.getlist(key) != [value] for key, value in window.query().items()
        ):
            raise HTTPException(403, "Social brief unavailable")
        days, tz, start, end = window.schedule.days, window.schedule.timezone, window.start, window.end
    tz = _brief_timezone(tz)
    fixed_window = _brief_fixed_window(start, end, days)
    key = f"social_triage:{tenant_id}:{actor.id}"
    try:
        brief = await preview(
            tenant_id,
            actor.id,
            days=days,
            overrides=request.session.get(key, {}),
            **({"timezone_name": tz} if tz else {}),
            **fixed_window,
        )
    except PermissionError:
        raise HTTPException(403, "Social brief unavailable") from None
    except ValueError:
        raise HTTPException(400, "Invalid report window or timezone") from None
    except Exception:
        return render(
            request,
            "web/social_brief.html",
            section="digests",
            brief=None,
            days=days,
            error="Социальный источник или сервис сводки временно недоступен. Полнота данных не подтверждена.",
            status_code=503,
        )
    can_schedule = perms_can(request, "agenttask", "create") and perms_can(request, "agenttask", "update")
    inbox_delivery = None
    if not historical and can_schedule:
        from sqlalchemy.exc import SQLAlchemyError

        from app.services.social.brief_delivery_status import InboxDeliveryStatus, inbox_status

        try:
            inbox_delivery = await inbox_status(tenant_id, actor.id)
        except (PermissionError, SQLAlchemyError):
            inbox_delivery = InboxDeliveryStatus()
    response = render(
        request,
        "web/social_brief.html",
        section="digests",
        brief=brief,
        days=days,
        can_schedule=can_schedule,
        inbox_delivery=inbox_delivery,
    )
    if historical:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


@router.post("/morning/correct")
async def morning_brief_correct(
    request: Request,
    analysis_id: int = Form(...),
    category: str = Form(...),
    days: int = Form(1),
    token: str = Form("", alias="_csrf"),
    tz: Annotated[str | None, Form()] = None,
    start: Annotated[date | None, Form()] = None,
    end: Annotated[date | None, Form()] = None,
):
    from fastapi import HTTPException

    from app.services.social.morning_brief import preview

    if not ensure_csrf(request, token):
        raise HTTPException(403, "Invalid CSRF")
    actor = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    if actor is None or tenant_id is None or days not in range(1, 32):
        raise HTTPException(403, "Workspace and actor required")
    if category not in {"needs_attention", "can_wait", "uncertain", "restore"}:
        raise HTTPException(400, "Invalid classification")
    tz = _brief_timezone(tz)
    fixed_window = _brief_fixed_window(start, end, days)
    try:
        brief = await preview(tenant_id, actor.id, days=days, **({"timezone_name": tz} if tz else {}), **fixed_window)
    except PermissionError:
        raise HTTPException(403, "Social brief unavailable") from None
    except ValueError:
        raise HTTPException(400, "Invalid report window or timezone") from None
    except Exception:
        raise HTTPException(503, "Social brief service unavailable") from None
    reference = f"analysis:{analysis_id}"
    if not any(item.authoritative_ref == reference for item in brief.items):
        raise HTTPException(404, "Evidence unavailable")
    key = f"social_triage:{tenant_id}:{actor.id}"
    decisions = dict(request.session.get(key, {}))
    if category == "restore":
        decisions.pop(reference, None)
    else:
        # Bound cookie/session size. This state stores references and decisions only.
        decisions.pop(reference, None)
        decisions[reference] = category
        decisions = dict(list(decisions.items())[-20:])
    request.session[key] = decisions
    query = urlencode(
        {
            "days": days,
            **({"tz": tz} if tz else {}),
            **({"start": start.isoformat(), "end": end.isoformat()} if fixed_window else {}),
        }
    )
    return RedirectResponse(f"/digests/morning?{query}", status_code=303)


@router.post("/morning/schedule")
async def morning_brief_schedule(
    request: Request,
    local_time: Annotated[str, Form()],
    tz: Annotated[str, Form()],
    days: Annotated[int, Form()] = 1,
    channel: Annotated[str, Form()] = "inbox",
    confirm_external: Annotated[bool, Form()] = False,
    token: Annotated[str, Form(alias="_csrf")] = "",
):
    from fastapi import HTTPException

    from app.services.social.brief_schedule import configure_schedule

    if not ensure_csrf(request, token):
        raise HTTPException(403, "Invalid CSRF")
    actor = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    if actor is None or tenant_id is None:
        raise HTTPException(403, "Workspace and actor required")
    if channel != "inbox" and not confirm_external:
        raise HTTPException(400, "Explicit notification permission required")
    zone = _brief_timezone(tz)
    if zone is None:
        raise HTTPException(400, "Timezone required")
    try:
        await configure_schedule(
            tenant_id,
            actor.id,
            local_time=local_time,
            timezone_name=zone,
            days=days,
            channel=channel,
            notify_confirmed=confirm_external,
        )
    except PermissionError:
        raise HTTPException(403, "Social schedule unavailable") from None
    except ValueError:
        raise HTTPException(400, "Invalid schedule or conflicting task") from None
    add_flash(request, "success", "Расписание уведомлений сохранено. Тихие часы применяются перед внешней доставкой.")
    query = urlencode({"days": days, "tz": zone})
    return RedirectResponse(f"/digests/morning?{query}", status_code=303)


PERIOD_LABELS = {"day": "ежедневно", "week": "еженедельно", "month": "ежемесячно"}
SCHEDULE_LABELS = {"day": "каждый день в 09:00", "week": "по понедельникам в 09:00", "month": "1-го числа в 09:00"}


async def _identity(session, *, edit=False):
    if is_bypass() or type(current_tenant_id()) is not int:
        raise HTTPException(403, "Workspace required")
    try:
        identity = await task_service.action_actor(session, ActionType.UPDATE if edit else ActionType.VIEW)
    except PermissionError:
        raise HTTPException(403, "Task access required") from None
    if not _permits(identity, "digestrun", ActionType.VIEW):
        raise HTTPException(403, "digestrun.view required")
    return identity


async def _subscription(session, subscription_id, *, edit=False):
    identity = await _identity(session, edit=edit)
    row = await session.scalar(
        select(DigestSubscription)
        .where(DigestSubscription.tenant_id == identity[0], DigestSubscription.id == subscription_id)
        .with_for_update()
        if edit
        else select(DigestSubscription).where(
            DigestSubscription.tenant_id == identity[0], DigestSubscription.id == subscription_id
        )
    )
    if row is None:
        raise HTTPException(404, "Subscription unavailable")
    try:
        await task_service._task(session, row.task_id, identity, lock=edit)
    except PermissionError:
        raise HTTPException(403, "Task access required") from None
    except (LookupError, PlannerUnavailable):
        raise HTTPException(404, "Task unavailable") from None
    return identity, row


async def _visible_analysis_ids(session, task_id, identity):
    ids = set()
    runs = await session.scalars(
        select(TaskRun).where(
            TaskRun.tenant_id == identity[0],
            TaskRun.task_id == task_id,
            TaskRun.admitted_inputs_encrypted != "",
        )
    )
    for run in runs:
        ids.update(ref["id"] for ref in await visible_artifacts(session, run, identity) if ref["kind"] == "analysis")
    return ids


async def _schedule_timings(session, tenant_id, rows):
    """An absent alias cannot prove a due time. Batch history has its own receipts."""
    from app.services.notifications.attention import legacy_schedules_available

    ids = [row.schedule_id for row in rows if row.is_active]
    if not ids or not await legacy_schedules_available(session):
        return {}

    from app.models import AgentTask

    aliases = await session.execute(
        select(
            AgentTask.id,
            AgentTask.tenant_id,
            AgentTask.job_type,
            AgentTask.name,
            AgentTask.cron_expr,
            AgentTask.is_active,
            AgentTask.next_run_at,
        ).where(AgentTask.tenant_id == tenant_id, AgentTask.id.in_(ids))
    )
    return {row.id: row for row in aliases}


async def _center_data(session, identity):
    tasks = list(
        await session.scalars(
            select(Task)
            .where(Task.tenant_id == identity[0], task_service.visibility(identity[1], identity[2]))
            .order_by(Task.id.desc())
        )
    )
    by_task = {task.id: task for task in tasks}
    subscriptions_rows = list(
        await session.scalars(
            select(DigestSubscription)
            .where(DigestSubscription.tenant_id == identity[0], DigestSubscription.task_id.in_(by_task))
            .order_by(DigestSubscription.id.desc())
        )
    )
    schedules = await _schedule_timings(session, identity[0], subscriptions_rows)
    channels = list(
        await session.scalars(
            select(TenantChannel).where(
                TenantChannel.tenant_id == identity[0],
                TenantChannel.is_active.is_(True),
                TenantChannel.is_digest_target.is_(True),
            )
        )
    )
    targets = [f"{row.channel} · {row.chat_id}" for row in channels]
    result, available, history = [], [], []
    subscribed = {row.task_id for row in subscriptions_rows}
    visible = {}
    for task in tasks:
        visible[task.id] = await _visible_analysis_ids(session, task.id, identity)
        if task.id not in subscribed and visible[task.id] and await task_service._can_edit(session, task, identity):
            available.append({"id": task.id, "title": task_service.project(task).title})
    workspace = await session.get(Tenant, identity[0]) if subscriptions_rows else None
    timezone_name = resolve_tz(workspace) if workspace is not None and workspace.is_active else None
    owned_ids = {row.id for row in subscriptions_rows if row.creator_id == identity[1] and row.native_epoch is not None}
    latest = await delivery_status.latest_batches(session, identity[0], owned_ids)
    for row in subscriptions_rows:
        task = by_task[row.task_id]
        state, next_run, saved_run = delivery_status.timing(
            row, schedules.get(row.schedule_id), owner=row.creator_id == identity[1], timezone_name=timezone_name
        )
        outcome, outcome_at = delivery_status.outcome(
            row, latest.get(row.id), visible[row.task_id], viewer_id=identity[1]
        )
        result.append(
            {
                "id": row.id,
                "task_id": row.task_id,
                "title": task_service.project(task).title,
                "period": row.period,
                "active": row.is_active,
                "status": state,
                "schedule": SCHEDULE_LABELS.get(row.period),
                "schedule_timezone": timezone_name,
                "next_run": next_run,
                "saved_run": saved_run,
                "last_outcome": outcome,
                "manual_unavailable": row.native_epoch is not None,
                "outcome_at": outcome_at,
                "targets": targets,
                "can_edit": task_service.action_allowed(identity, ActionType.UPDATE)
                and await task_service._can_edit(session, task, identity),
            }
        )
    sub_map = {row.id: row for row in subscriptions_rows}
    batches = await session.scalars(
        select(DigestSubscriptionBatch)
        .where(
            DigestSubscriptionBatch.tenant_id == identity[0],
            DigestSubscriptionBatch.subscription_id.in_(sub_map),
        )
        .order_by(DigestSubscriptionBatch.created_at.desc())
        .limit(HISTORY_LIMIT)
    )
    for batch in batches:
        row = sub_map[batch.subscription_id]
        if not set(batch.analysis_ids).issubset(visible[row.task_id]):
            continue
        history.append(
            {
                "task_title": task_service.project(by_task[row.task_id]).title,
                "task_id": row.task_id,
                "period": f"{batch.period_start} — {batch.period_end}",
                "status": batch.status,
                "error": batch.error,
                "created_at": batch.created_at,
            }
        )
    # Preserve transport history that predates task subscriptions, without
    # inventing task provenance or exposing saved task-summary content.
    linked_runs = select(DigestSubscriptionBatch.run_id).where(
        DigestSubscriptionBatch.tenant_id == identity[0], DigestSubscriptionBatch.run_id.is_not(None)
    )
    legacy_runs = await session.scalars(
        select(DigestRun)
        .where(
            DigestRun.tenant_id == identity[0],
            DigestRun.id.not_in(linked_runs),
            ~((DigestRun.status == "built") & (DigestRun.channel == "web") & DigestRun.agent_task_id.is_(None)),
        )
        .order_by(DigestRun.created_at.desc())
        .limit(HISTORY_LIMIT)
    )
    for run in legacy_runs:
        history.append(
            {
                "task_title": "Доставка без привязки к задаче",
                "task_id": None,
                "period": f"{run.period} · {run.period_start} — {run.period_end}",
                "status": run.status,
                "error": run.error,
                "created_at": run.created_at,
                "channel": run.channel,
                "cost": run.llm_cost,
            }
        )
    history.sort(key=lambda item: item["created_at"], reverse=True)
    history = history[:HISTORY_LIMIT]
    return {
        "subscriptions": result,
        "available_tasks": available,
        "history": history,
        "can_create": _permits(identity, "digestrun", ActionType.CREATE),
    }


async def _page(request: Request, *, preview_text=None):
    data = {"subscriptions": [], "available_tasks": [], "history": [], "can_create": False, "can_view": False}
    if perms_can(request, "digestrun", "view"):
        async with async_session_maker() as session:
            try:
                identity = await _identity(session)
            except HTTPException as error:
                if error.status_code != 403:
                    raise
            else:
                data.update(await _center_data(session, identity), can_view=True)
    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    delivery, delivery_unavailable = None, False
    if tenant_id is not None and user is not None:
        # P8-T11: fresh role grants of the active workspace; no operator bypass.
        try:
            from app.core.access_catalog import workspace_grants
            from app.services.notifications.delivery_signal import delivery_scope, workspace_signal

            web_perms = getattr(request.state, "web_perms", None)
            codename = web_perms.workspace_role if web_perms is not None else None
            scope = delivery_scope(tenant_id, user.id, codename, workspace_grants(codename))
            if scope is not None:
                delivery = await workspace_signal(scope)
        except Exception:
            delivery_unavailable = True

    service_ctx: dict[str, Any] = {}
    if not data.get("subscriptions"):
        from app.web.section_services import section_service_context

        service_ctx = await section_service_context(request, "digests")

    return render(
        request,
        "web/digests.html",
        section="digests",
        **service_ctx,
        periods=PERIODS,
        period_labels=PERIOD_LABELS,
        timezone_name=request_timezone(request),
        preview_text=preview_text,
        delivery=delivery,
        delivery_unavailable=delivery_unavailable,
        runs=[],
        **data,
    )


def _check_form(request, form):
    if not ensure_csrf(request, form.get("_csrf", "")) or any(len(form.getlist(key)) != 1 for key in form):
        raise HTTPException(403, "Invalid form")


def _period(form):
    period = form.get("period")
    if period not in subscriptions.PRESETS:
        raise HTTPException(422, "Invalid digest period")
    return period


@router.post("/subscriptions")
async def digest_add(request: Request):
    form = await request.form()
    _check_form(request, form)
    try:
        task_id = int(form.get("task_id", ""))
    except ValueError:
        raise HTTPException(422, "Invalid task") from None
    period = _period(form)
    async with async_session_maker() as session, session.begin():
        identity = await _identity(session, edit=True)
        try:
            task = await task_service._task(session, task_id, identity, lock=True)
            if await subscriptions.for_task(session, task_id) is not None:
                raise HTTPException(409, "Subscription already exists")
            if not await _visible_analysis_ids(session, task.id, identity):
                raise HTTPException(422, "Task has no available analyses")
            await subscriptions.configure(session, task_id, period, timezone_name=request_timezone(request))
        except PermissionError:
            raise HTTPException(403, "Subscription edit denied") from None
        except (LookupError, PlannerUnavailable):
            raise HTTPException(404, "Task unavailable") from None
    return RedirectResponse("/digests", status_code=303)


@router.post("/subscriptions/{subscription_id}/edit")
async def digest_edit(request: Request, subscription_id: int):
    form = await request.form()
    _check_form(request, form)
    period = _period(form)
    async with async_session_maker() as session, session.begin():
        _, row = await _subscription(session, subscription_id, edit=True)
        active = row.is_active
        try:
            await subscriptions.configure(session, row.task_id, period, timezone_name=request_timezone(request))
            if not active:
                await subscriptions.configure(session, row.task_id, "no", timezone_name=request_timezone(request))
        except PermissionError:
            raise HTTPException(403, "Subscription edit denied") from None
    return RedirectResponse("/digests", status_code=303)


def _task_return_url(request: Request) -> str:
    """Back to the task page/drawer the toggle was clicked from, else /digests."""
    from urllib.parse import urlparse

    referer = urlparse(request.headers.get("referer") or "")
    if referer.path.startswith("/web/tasks/") and (not referer.netloc or referer.netloc == request.url.netloc):
        url = referer.path + (f"?{referer.query}" if referer.query else "")
        return url
    return "/digests"


@router.post("/subscriptions/{subscription_id}/toggle")
async def digest_toggle(request: Request, subscription_id: int):
    form = await request.form()
    _check_form(request, form)
    if form.get("enabled") not in {"0", "1"}:
        raise HTTPException(422, "Invalid toggle")
    async with async_session_maker() as session, session.begin():
        _, row = await _subscription(session, subscription_id, edit=True)
        try:
            await subscriptions.configure(
                session,
                row.task_id,
                row.period if form["enabled"] == "1" else "no",
                timezone_name=request_timezone(request),
            )
        except PermissionError:
            raise HTTPException(403, "Subscription edit denied") from None
    wants_json = "application/json" in (request.headers.get("accept") or "")
    if wants_json:
        from fastapi.responses import JSONResponse

        return JSONResponse({"active": form["enabled"] == "1"})
    return RedirectResponse(_task_return_url(request), status_code=303)


@router.post("/send-now")
async def digest_send_now(request: Request):
    form = await request.form()
    if not ensure_csrf(request, form.get("_csrf", "")):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse("/digests", status_code=302)
    denied = guard_web(request, "digestrun", "create", back="/digests")
    if denied is not None:
        return denied
    if any(len(form.getlist(key)) != 1 for key in form):
        raise HTTPException(403, "Invalid form")
    try:
        subscription_id = int(form.get("subscription_id", ""))
    except ValueError:
        raise HTTPException(422, "Subscription required") from None
    async with async_session_maker() as session, session.begin():
        identity, row = await _subscription(session, subscription_id, edit=True)
        if not row.is_active or not _permits(identity, "digestrun", ActionType.CREATE):
            raise HTTPException(403, "Active subscription and digestrun.create required")
        cutoff = datetime.now(timezone.utc)
        viewer_rows = await subscriptions._analyses(session, row, identity, cutoff)
        try:
            async with subscriptions._principal(session, row) as principal:
                sender_rows = await subscriptions._analyses(session, row, principal, cutoff)
        except PermissionError:
            raise HTTPException(403, "Subscription principal unavailable") from None
        if not {item.id for item in sender_rows}.issubset({item.id for item in viewer_rows}):
            raise HTTPException(403, "Delivery evidence unavailable")
        if row.native_epoch is not None:
            # The locked native cursor cannot use the legacy manual worker.
            raise HTTPException(409, "Для этой подписки ручная отправка пока недоступна.")
        # Never change the background principal as a side effect of sending.
        # The worker rechecks that principal and all frozen evidence before delivery.
        pending = await session.scalar(
            select(Job.id)
            .where(
                Job.tenant_id == identity[0],
                Job.agent_task_id == row.schedule_id,
                Job.status.in_(("pending", "running")),
            )
            .limit(1)
        )
        if pending is None:
            await Job.objects.enqueue(
                subscriptions.JOB_TYPE,
                {},
                agent_task_id=row.schedule_id,
                initiated_by_user_id=identity[1],
                session=session,
            )
    add_flash(
        request, "success", "Рассылка поставлена в очередь. Уже отправленные результаты повторно не отправляются."
    )
    return RedirectResponse("/digests", status_code=303)


async def task_digest_link(task_id):
    """Digest status and one-click toggle for the task card and results body."""
    async with async_session_maker() as session:
        try:
            identity = await _identity(session)
        except HTTPException as error:
            if error.status_code == 403:
                return None
            raise
        task = await task_service._task(session, task_id, identity)
        row = await subscriptions.for_task(session, task_id)
        active = bool(row is not None and row.is_active)
        can_edit = task_service.action_allowed(identity, ActionType.UPDATE) and await task_service._can_edit(
            session, task, identity
        )
        # Enabling needs digestrun.create (mirrors the digests page buttons);
        # pausing an existing subscription does not.
        can_toggle = bool(can_edit and (active or _permits(identity, "digestrun", ActionType.CREATE)))
        return {
            "label": PERIOD_LABELS[row.period] if active else "выключена",
            "period_label": PERIOD_LABELS[row.period] if row is not None else None,
            "active": active,
            "last_sent": row.last_sent_at if row is not None else None,
            "href": f"/web/digests#subscription-{row.id}" if row is not None else "/web/digests",
            "subscription_id": row.id if row is not None else None,
            "task_id": task_id,
            "can_toggle": can_toggle,
            "action_label": "Отключить рассылку" if active else "Включить рассылку",
        }
