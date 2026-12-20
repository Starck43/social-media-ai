"""Single-row, workspace-bound SQLAdmin operations. Never run a handler here."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException
from itsdangerous import BadData
from markupsafe import Markup
from sqlalchemy import select
from starlette.responses import RedirectResponse

from app.admin.actions import render_action_confirmation, verified_action_form
from app.admin.csrf import ensure_session_id, get_csrf_manager
from app.admin.work_task_ops import WorkTaskOpsAdmin
from app.core.database import async_session_maker
from app.core.permissions import get_current_user
from app.core.tenant_context import current_tenant_id
from app.jobs.claim_outcomes import JobClaim
from app.jobs.operator_policy import available_operations, operator_stamp, permitted
from app.jobs.progress import read_action_snapshot, read_snapshot
from app.jobs.queue_diagnostics import _job_has_attention, _job_requires_review, _safe_job_diagnostic, queue_signals
from app.models.managers.job_manager import web_page_status_criteria
from app.models.scheduling.job import Job
from app.models.scheduling.maintenance import MaintenanceSchedule

OPERATIONS = {
    "replay": ("Повторить запуск", "В очередь добавится новый запуск. Возможны расходы. Исходная запись сохранится."),
    "cancel": (
        "Остановить выполнение",
        "Воркер не сможет записать итог этого запуска. Уже выполненные внешние действия не отменятся.",
    ),
    "delete": (
        "Удалить запись",
        "Запись исчезнет из очереди без возможности восстановления. Другие запуски не изменятся.",
    ),
}
STATES = {
    "pending": ("Ожидает", "secondary"),
    "running": ("В работе", "blue"),
    "done": ("Завершено", "green"),
    "failed": ("Ошибка", "red"),
}


def queue_query(query, request):
    queue = request.query_params.get("queue", "active")
    if queue == "active":
        return query.where(web_page_status_criteria(Job, ["pending", "running", "failed"], True))
    if queue == "history":
        return query.where(web_page_status_criteria(Job, ["done"], False))
    return query


def status_badge(job, _):
    label, color = STATES.get(job.status, ("Неизвестно", "secondary"))
    signals = queue_signals([job], datetime.now(timezone.utc))
    if _job_has_attention(job) or _job_requires_review(job):
        label, color = "Нужна проверка", "orange"
    elif signals["overdue_pending"]:
        label, color = "Задержка", "orange"
    elif signals["stale_running"]:
        label, color = "Нет сигнала", "orange"
    badge = Markup('<span class="badge bg-{}-lt">{}</span>').format(color, label)
    from app.web.task_progress import progress_heartbeat_fresh

    if job.status == "running" and progress_heartbeat_fresh(job):
        # Historical JSON can contain a malformed/non-scalar phase. Never
        # render arbitrary fields or interrupt inspection of the whole queue.
        try:
            progress = read_snapshot(job.result, job.attempts) or read_action_snapshot(job.result, job.attempts)
        except (TypeError, ValueError):
            progress = None
        if progress and progress["total"] and isinstance(job.payload, dict) and not job.payload.get("dry_run"):
            badge += Markup(' <progress aria-label="Обработано" value="{}" max="{}"></progress> {} / {}').format(
                progress["completed"], progress["total"], progress["completed"], progress["total"]
            )
    return badge


def _actor(request):
    actor = getattr(request.state, "admin_user", None)
    if (
        actor is None
        or not actor.is_active
        or not actor.has_admin_access()
        or type(actor.id) is not int
        or actor.id <= 0
        or getattr(get_current_user(), "id", None) != actor.id
    ):
        raise HTTPException(403, "Недостаточно прав")
    return actor


SCHEDULE_TITLES = {
    "hourly-learn": "Обновление памяти",
    "weekly-reflect": "Еженедельный обзор памяти",
    "comms-outbox-dispatch": "Исходящие сообщения",
    "document-approvals-expire": "Сроки согласования",
    "planner-reminders-dispatch": "Напоминания планировщика",
    "comms-email-sync": "Синхронизация почты",
    "calendar-sync": "Синхронизация календаря",
    "planner-events-daily": "События планировщика",
}


async def _schedule_summary(tenant):
    def stamp(value):
        return value.astimezone(timezone.utc).strftime("%d.%m.%Y %H:%M") if value else "—"

    async with async_session_maker() as db:
        rows = await db.scalars(
            select(MaintenanceSchedule)
            .where(MaintenanceSchedule.tenant_id == tenant, MaintenanceSchedule.name.in_(SCHEDULE_TITLES.keys()))
            .order_by(MaintenanceSchedule.next_run_at, MaintenanceSchedule.id)
        )
        results = []
        for row in rows:
            if not row.enabled:
                result = "На паузе"
            elif row.last_checked_at is None:
                result = "Ещё не проверяли"
            elif row.last_skip_reason == "empty":
                result = "Нет работы к запуску"
            elif row.last_skip_reason == "in_flight":
                result = "Предыдущий запуск ещё не завершён"
            elif row.last_skip_reason is None and row.last_job_id and row.last_checked_at == row.last_run_at:
                result = "Задание создано"
            else:
                result = "Нужна проверка"
            results.append(
                dict(
                    title=SCHEDULE_TITLES[row.name],
                    checked=stamp(row.last_checked_at),
                    due=stamp(row.next_run_at) if row.enabled else "—",
                    result=result,
                )
            )
        return results


async def summary(request):
    actor = _actor(request)
    try:
        async with WorkTaskOpsAdmin._scope(request, actor):
            if permitted("view"):
                tenant = current_tenant_id()
                stats, signals = await Job.objects.overview_for_web(tenant)
                return {
                    "tenant": tenant,
                    "stats": stats,
                    "signals": signals,
                    "schedules": await _schedule_summary(tenant),
                }
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
    return None


async def controls(request, job):
    actor = _actor(request)
    diagnostic = (
        _safe_job_diagnostic(job)
        if job.status == "failed" or _job_has_attention(job) or _job_requires_review(job)
        else None
    )
    data = {"badge": status_badge(job, None), "diagnostic": diagnostic, "actions": []}
    try:
        async with WorkTaskOpsAdmin._scope(request, actor), async_session_maker() as session:
            for operation in await available_operations(session, job):
                url = request.url_for("admin:view-job-operate_job", operation=operation).include_query_params(
                    pks=job.id
                )
                data["actions"].append((operation, OPERATIONS[operation][0], url))
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
    return data


def _pk(values):
    keys = values.getlist("pks")
    if len(keys) != 1 or not isinstance(keys[0], str):
        raise HTTPException(400, "Выберите один запуск")
    value = keys[0]
    if (
        not value.isascii()
        or not value.isdecimal()
        or value.startswith("0")
        or len(value) > 10
        or int(value) > 2147483647
    ):
        raise HTTPException(400, "Некорректный номер запуска")
    return int(value)


async def operate(view, request):
    actor = _actor(request)
    operation = request.path_params["operation"]
    if operation not in OPERATIONS:
        raise HTTPException(404)
    writing = request.method == "POST"
    fields = await verified_action_form(request) if writing else request.query_params
    if writing and (
        request.query_params
        or set(fields) != {"receipt", "csrf_token", "pks"}
        or len(fields.getlist("receipt")) != 1
        or len(fields.getlist("csrf_token")) != 1
    ):
        raise HTTPException(400, "Подтвердите действие заново")
    job_id = _pk(fields)
    async with WorkTaskOpsAdmin._scope(request, actor):
        if not permitted(operation):
            raise HTTPException(403, "Недостаточно прав")
        tenant = current_tenant_id()
        async with async_session_maker() as session:
            job = await session.scalar(select(Job).where(Job.id == job_id, Job.tenant_id == tenant))
            if job is None:
                raise HTTPException(404)
            if operation not in await available_operations(session, job):
                raise HTTPException(409, "Эта операция недоступна для выбранного запуска")
        label, warning = OPERATIONS[operation]
        stamp = operator_stamp(job)
        approval = [actor.id, tenant, job_id, operation, stamp]
        serializer = get_csrf_manager(request).serializer
        salt = "job-operation:" + ensure_session_id(request)
        if not writing:
            return await render_action_confirmation(
                view,
                request,
                title=f"{label} · #{job_id}",
                message=f"Рабочее пространство #{tenant}. {warning}",
                fields=[
                    {"name": "receipt", "type": "hidden", "label": "", "value": serializer.dumps(approval, salt=salt)}
                ],
                submit_label=label,
                cancel_url=str(request.url_for("admin:details", identity="job", pk=job_id)),
            )
        receipt = fields["receipt"]
        if not isinstance(receipt, str) or len(receipt) > 1024:
            raise HTTPException(400, "Некорректное подтверждение")
        try:
            expected = serializer.loads(receipt, salt=salt, max_age=300)
        except BadData as exc:
            raise HTTPException(403, "Подтвердите действие заново") from exc
        conflict = HTTPException(409, "Запуск изменился или действие недоступно. Обновите страницу.")
        if expected != approval:
            raise conflict
        if operation == "replay":
            try:
                new_job = await Job.objects.enqueue_replay(
                    job_id, initiated_by_user_id=actor.id, expected_operator_state=stamp
                )
            except ValueError as exc:
                raise conflict from exc
            message = f"В очередь добавлен запуск #{new_job.id}"
        elif operation == "cancel":
            if not await Job.objects.cancel_running(JobClaim.capture(job), expected_operator_state=stamp):
                raise conflict
            message = f"Отмена запуска #{job_id} записана. Проверьте уже выполненные внешние действия."
        else:
            if not await Job.objects.delete_manual_receipt(job_id, expected_operator_state=stamp):
                raise conflict
            message = f"Запись #{job_id} удалена"
        request.session["admin_message"] = {"type": "success", "message": message}
        return RedirectResponse(request.url_for("admin:list", identity="job"), status_code=303)
