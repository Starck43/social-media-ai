"""Today display policy. No scheduler, approval or task mutation is invoked."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timezone

PRIORITIES = {"critical": (0, "Критический"), "high": (1, "Высокий"), "medium": (2, "Обычный"), "low": (3, "Низкий")}
RUN_STATES = {
    "done": "Успех",
    "failed": "Ошибка",
    "cancelled": "Отменён",
    "running": "В работе",
    "pending": "В очереди",
    "unknown": "Результат не подтверждён",
    "skipped": "Пропущен",
}


def _local(value, now):
    if not isinstance(value, datetime):
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(now.tzinfo)


def describe(row, schedule, now):
    """Only actual schedules recur. A missed run is not an overdue obligation.

    A planner RRULE uses its due date as occurrence anchor, not final deadline.
    A standalone cron can have a separate task deadline which terminates display.
    """
    due_at = _local(getattr(schedule, "due_at", None), now)
    due_day = getattr(schedule, "due_date", None) or (due_at.date() if due_at else None)
    recurrence = getattr(schedule, "recurrence", None)
    cron = getattr(row, "trigger_exists", False)
    external = getattr(row, "recurrence_source", "planner") != "planner"
    recurring = bool(recurrence or cron or external)
    status = str(getattr(row, "status", "todo"))
    paused = getattr(row, "paused_at", None)
    today = now.date()
    late = (due_at < now if due_at else due_day < today) if due_day else False
    if (
        status in {"cancelled", "done"}
        or recurring
        and not paused
        and cron
        and not getattr(row, "trigger_enabled", False)
    ):
        return None
    if cron and not recurrence and late:
        return None
    if recurrence:
        from app.services.planner.recurrence import parse_rule

        try:
            rule = parse_rule(recurrence, timed=due_at is not None)
            until = rule.until
            if (until is not None and until < (now if isinstance(until, datetime) else today)) or (
                rule.count is not None and getattr(row, "occurrence_index", 0) >= rule.count
            ):
                return None
        except (TypeError, ValueError):
            # A malformed/unresolvable recurrence must never convert into an overdue task.
            pass
    next_due = _local(getattr(row, "trigger_next", None), now)
    bucket = (
        "snoozed"
        if paused
        else (
            "overdue"
            if late and not recurring
            else "today" if due_day == today or (next_due and next_due.date() == today) else "current"
        )
    )
    priority = str(getattr(row, "priority", "medium"))
    rank, label = PRIORITIES.get(priority, (4, "Не указан"))
    deadline = due_at.strftime("%d.%m, %H:%M") if due_at else due_day.strftime("%d.%m.%Y") if due_day else ""
    deadline_at = due_at or (datetime.combine(due_day, time.max, tzinfo=now.tzinfo) if due_day else None)
    last = RUN_STATES.get(getattr(row, "last_run_status", None))
    return {
        "agenda_bucket": bucket,
        "priority_label": label,
        "priority_rank": rank,
        "deadline_label": deadline,
        "deadline_sort": deadline_at.timestamp() if deadline_at else float("inf"),
        "recurring": recurring,
        "last_run_label": last or "Запусков пока нет",
        "last_run_exists": last is not None,
        "next_run_label": next_due.strftime("%d.%m, %H:%M") if next_due else "",
        "is_urgent": not paused and (bucket == "overdue" or rank <= 1),
        "can_complete": bool(getattr(row, "may_complete", False) and not paused),
        "task_version": getattr(row, "version", 0),
        "can_delegate": bool(getattr(row, "delegable", False) and not paused),
        "canonical": bool(getattr(row, "canonical_task", False)),
    }


def pack_agenda(items, states, limit=5):
    """One row per source item, explicit snooze separate from close and read."""
    groups = {key: [] for key in ("today", "overdue", "current", "snoozed")}
    for item in items:
        if item.get("is_done"):
            continue
        key = item.get("item_key")
        state = states.get(key, {}).get("state")
        if state == "dismissed":
            continue
        bucket = "snoozed" if state == "snoozed" else item.get("agenda_bucket", "today")
        if bucket not in groups:
            continue
        groups[bucket].append({**item, "actor_state": state})
    for bucket, rows in groups.items():
        rows.sort(
            key=lambda r: (
                r.get("priority_rank", 4),
                r.get("deadline_sort", float("inf")),
                r.get("time_label") or "99:99",
                r.get("id", 0),
            )
        )
        groups[bucket] = rows[:limit]
    return groups


async def decorate_tasks(session, rows, identity):
    """Batch metadata only for already authorized canonical tasks; no artifact bodies."""
    from sqlalchemy import func, select

    from app.models.planner import TaskPlanRevision, TaskRun, TaskTrigger
    from app.services.planner.canonical_tasks import task_service
    from app.services.task_chat import task_chat_service
    from app.services.task_execution_plans import execution_plan_service
    from app.types import ActionType

    if not rows:
        return {}
    tenant_id, _, _ = identity
    task_ids = [row.id for row in rows]
    triggers = {
        t.task_id: t
        for t in (
            await session.scalars(
                select(TaskTrigger).where(TaskTrigger.tenant_id == tenant_id, TaskTrigger.task_id.in_(task_ids))
            )
        ).all()
    }
    # Last actual admission (including failed/skipped). Never fabricate success from next_due_at.
    ordered = (
        select(
            TaskRun.task_id,
            TaskRun.status,
            func.row_number()
            .over(partition_by=TaskRun.task_id, order_by=(TaskRun.effective_at.desc(), TaskRun.id.desc()))
            .label("n"),
        )
        .where(TaskRun.tenant_id == tenant_id, TaskRun.task_id.in_(task_ids))
        .subquery()
    )
    last = dict((await session.execute(select(ordered.c.task_id, ordered.c.status).where(ordered.c.n == 1))).all())
    plans = set(
        await session.scalars(
            select(TaskPlanRevision.task_id)
            .where(TaskPlanRevision.tenant_id == tenant_id, TaskPlanRevision.task_id.in_(task_ids))
            .distinct()
        )
    )
    may_update = task_service.action_allowed(identity, ActionType.UPDATE)
    details = {}
    for row in rows:
        trigger = triggers.get(row.id)
        can_edit = (
            may_update
            and row.status in {"todo", "in_progress"}
            and await task_service._can_edit(session, row, identity)
        )
        delegable = False
        if row.id in plans and can_edit and not row.paused_at:
            # Preview is the project's non-writing resource, scenario, runtime and payer preflight.
            # It does not reserve budget, generate an answer, launch or schedule a run.
            try:
                chat = await task_chat_service.open_task_chat(row.id, session=session)
                if chat.available:
                    pinned = await execution_plan_service.get_plan(row.id, session=session)
                    if pinned.get("plan"):
                        preview = await execution_plan_service.preview(
                            row.id, json.dumps(pinned["plan"]), session=session
                        )
                        delegable = preview.get("runnable") is True and bool(preview.get("operations"))
            except (ValueError, PermissionError, LookupError):
                pass
        details[row.id] = dict(
            trigger_exists=trigger is not None,
            trigger_enabled=bool(trigger and trigger.enabled),
            trigger_next=trigger.next_due_at if trigger else None,
            last_run_status=last.get(row.id),
            occurrence_index=row.occurrence_index,
            may_complete=can_edit,
            delegable=delegable,
        )
    return details
