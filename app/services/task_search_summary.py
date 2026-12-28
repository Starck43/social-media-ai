"""Safe search progress for both the launch modal and the run history."""

from datetime import datetime, timezone

from sqlalchemy import select

from app.models.planner import TaskTrigger
from app.models.planner.task_run import TaskSearchBatch
from app.services.task_search_batches import WAIT, preview, report

AUTO_BLOCKS = {
    "capacity": "Не удалось продолжить автоматически. Освободите место для расписания в рабочем пространстве.",
    "deadline": "Не удалось продолжить автоматически. Срок расписания истёк. Измените срок задачи.",
    "access": "Не удалось продолжить автоматически. Попросите администратора восстановить права на запуск задачи.",
}

REASONS = {
    "more": "Достигнут лимит запуска. Остались непроверенные публикации.",
    "unknown": "Полнота сбора не подтверждена. Повторные записи будут исключены.",
    "daily": "Дневной лимит исчерпан.",
    "policy": "Лимит недоступен. Проверьте настройки или обратитесь к администратору.",
    "review": "Результат не подтверждён. Повтор заблокирован, чтобы избежать двойного списания.",
    "failure": "Ошибка сбора. Проверьте подключение и условия поиска.",
    "automatic": "Сбор продолжится автоматически.",
    "slice": "Проверяем следующую часть периода.",
    "approved": "Продолжение запланировано.",
    "stopped": "Сбор остановлен. Для нового поиска измените условия.",
    "skipped": "Остаток периода пропущен. Собранные записи сохранены.",
}


def summary(batch):
    snap = batch.snapshot
    status = batch.status
    reason = REASONS.get(status)
    auto_blocked = AUTO_BLOCKS.get(snap.get("auto_blocked")) if status in ("automatic", "daily") else None
    if auto_blocked:
        reason = auto_blocked
    elif status in WAIT and snap.get("hard_limit") == "vk_cursor":
        reason = "VK не дал перейти к следующей странице. Сузьте период или уточните запрос."
    elif snap.get("replies_pending") and status == "unknown":
        reason = "Проверены не все комментарии."
    elif status == "daily" and (reset := (snap.get("budget") or {}).get("reset")):
        reason += f" Обновление {datetime.fromisoformat(reset).astimezone(timezone.utc):%d.%m.%Y %H:%M} UTC."
    live = status in ("pending", "running")
    settled = not live and status not in ("review", "cancelled", "stopped")
    pages = snap.get("pages") or {}
    done = pages.get("processed")
    expected = pages.get("expected")
    if (status == "complete" and expected != done) or snap.get("hard_limit"):
        expected = None
    segments = min(expected or 0, 24)
    return {
        "task_id": batch.task_id,
        "run_id": batch.run_id,
        "revision": batch.revision,
        "scheduled": snap["scheduled"],
        "status": status,
        "auto_blocked": bool(auto_blocked),
        "reason": reason,
        "received": snap["counts"]["scanned"] if settled else snap.get("received") if live else None,
        "saved": snap["counts"]["saved"] if settled else None,
        "window": snap.get("window") if batch.parent_id and settled else None,
        "pages": done,
        "expected": expected,
        "segments": segments,
        "filled": done * segments // expected if expected else 0,
        "capacity": pages.get("capacity"),
        "warning": pages.get("estimate") if pages.get("overflow") and status in ("running", "more") else None,
        "report": report(batch) if not live else None,
    }


async def run_search_summaries(session, task, identity, runs):
    """Only the current revision's latest checkpoint may authorize controls."""
    from app.services.task_run_triggers import schedule_cutoff
    from app.services.workspace.task_hub import may_edit_plan

    if not runs:
        return {}
    rows = await session.scalars(
        select(TaskSearchBatch).where(
            TaskSearchBatch.tenant_id == task.tenant_id,
            TaskSearchBatch.task_id == task.id,
            TaskSearchBatch.run_id.in_([run.id for run in runs]),
        )
    )
    result = {row.run_id: summary(row) for row in rows}
    if not result or task.paused_at or task.status in ("done", "cancelled"):
        return result
    current = result[max(result)]
    if current["status"] not in (*WAIT, "automatic", "approved", "slice", "review", "stopped"):
        return result
    view = await preview(session, task, identity)
    if not view or view["parent"] != current["run_id"] or view["revision"] != current["revision"]:
        return result
    if current["status"] in ("approved", "slice", "automatic") and not current["auto_blocked"]:
        current["follow"] = True
        if current["status"] != "automatic":
            return result
    if view["edit"]:
        if view["owner"] and await may_edit_plan(session, task, identity):
            current["edit"] = "edit=1#task-queries"
        elif not view["owner"]:
            from app.services.task_execution_plans import execution_plan_service
            from app.services.task_query_edit import editable_queries

            if editable_queries(await execution_plan_service._revision(session, task)):
                current["edit"] = "tab=manage#task-query-editor"
    if (
        current["auto_blocked"]
        or not view["runner"]
        or any(run.status in ("running", "pending", "unknown") for run in runs)
    ):
        return result
    if current["scheduled"]:
        hold = await session.scalar(
            select(TaskTrigger.search_hold).where(
                TaskTrigger.task_id == task.id,
                TaskTrigger.tenant_id == task.tenant_id,
                TaskTrigger.revision == current["revision"],
                TaskTrigger.principal_id == identity[1],
                TaskTrigger.enabled.is_(False),
            )
        )
        if not hold or hold.get("reason") != "limit":
            return result
        if (cutoff := schedule_cutoff(task)) and cutoff < datetime.now(timezone.utc):
            current["reason"] = "Срок расписания истёк. Измените срок задачи."
            return result
    current.update(
        actor=identity[1],
        workspace=identity[0],
        skip=True,
        can_continue=not view["blocked"] and not view["pending_auto"],
    )
    if view["budget_status"] and current["status"] not in ("daily", "policy", "automatic"):
        current["reason"] = REASONS[view["budget_status"]]
    elif current["can_continue"] and current["status"] in ("daily", "policy"):
        current["reason"] = "Лимит снова доступен. Можно продолжить поиск."
    return result
