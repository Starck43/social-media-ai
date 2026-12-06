"""Rolling run results (P22-T18) over the accepted P22-T04 receipts.

The window answers «что собрано за последние 24 часа» without inventing data:
the run time, origin, plan revision and pinned scenario come from the durable
receipt, counts come from the bounded step projection, and an unreported number
stays `None` rather than becoming zero.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, select

from app.core.database import async_session_maker
from app.core.pii import PIIError, decrypt_pii
from app.models.planner import Task, TaskRun
from app.models.planner.execution_plan import TaskPlanRevision
from app.services.planner.canonical_tasks import task_service
from app.services.task_run_admission import _permitted_result
from app.types import ActionType

ORIGIN_LABELS = {"manual": "Ручной запуск", "schedule": "По расписанию"}
SOURCE_LABELS = {
    "planner": "Задача",
    "calendar": "Календарь",
    "message": "Переписка",
    "document": "Документ",
    "commitment": "Договорённость",
}
STATUS_LABELS = {
    "pending": "Ожидает",
    "running": "Выполняется",
    "done": "Выполнено",
    "failed": "Ошибка",
    "cancelled": "Отменено",
    "skipped": "Пропущен",
    "unknown": "Статус неизвестен",
    "partial": "Частично",
}
MAX_HOURS = 168
PAGE_LIMIT = 100


def _outcome(status, coverage):
    """A completed run with partial coverage is «Частично», never «Выполнено»."""
    if status == "done" and coverage == "partial":
        return "partial"
    if status == "done":
        return "done"
    return status


def _observed(result):
    """Bounded step counts only; a missing count is unknown, not zero."""
    steps = (result or {}).get("steps")
    if not isinstance(steps, dict) or not steps:
        return None, 0
    counts = [item["count"] for item in steps.values() if type(item.get("count")) is int]
    return (sum(counts) if counts else None), len(steps)


def _scenario_names(definition_encrypted):
    """Pinned names from the run's own revision; later scenario edits cannot rename it."""
    try:
        definition = json.loads(decrypt_pii(definition_encrypted))
        if not isinstance(definition, dict):
            return []
        plan = definition.get("plan") or {}
        methodology = definition.get("methodology") or {}
        if not isinstance(plan, dict) or not isinstance(methodology, dict):
            return []
        scenarios = methodology.get("scenarios") or {}
        steps = plan.get("steps") or []
        if not isinstance(scenarios, dict) or not isinstance(steps, list):
            return []
        names = []
        for step in steps:
            if not isinstance(step, dict):
                continue
            scenario_id = step.get("scenario_id")
            entry = scenarios.get(str(scenario_id))
            name = entry.get("name") if isinstance(entry, dict) else None
            if isinstance(name, str) and name.strip() and name.strip() not in names:
                names.append(name.strip())
        return names
    except (PIIError, TypeError, ValueError, KeyError, AttributeError):
        return []


def _bound_scenario(names, limit=500):
    joined = ", ".join(names)
    if not joined:
        return None
    if len(joined) <= limit:
        return joined
    return joined[: limit - 3] + "..."


async def _scenarios_for(session, tenant_id, pairs):
    if not pairs:
        return {}
    rows = await session.scalars(
        select(TaskPlanRevision).where(
            TaskPlanRevision.tenant_id == tenant_id,
            TaskPlanRevision.task_id.in_(tuple({task_id for task_id, _ in pairs})),
            TaskPlanRevision.revision.in_(tuple({revision for _, revision in pairs})),
        )
    )
    by_pair = {(row.task_id, row.revision): row for row in rows}
    return {pair: _scenario_names(row.definition_encrypted) for pair, row in by_pair.items() if pair in pairs}


def _validate(hours, limit, before_at, before_id):
    if type(hours) is not int or not 1 <= hours <= MAX_HOURS:
        raise ValueError("invalid_window")
    if type(limit) is not int or not 1 <= limit <= PAGE_LIMIT:
        raise ValueError("invalid_page")
    if (before_at is None) != (before_id is None):
        raise ValueError("invalid_cursor")
    if before_id is not None and (type(before_id) is not int or before_id <= 0):
        raise ValueError("invalid_cursor")
    cursor = None
    if before_at is not None:
        try:
            parsed = datetime.fromisoformat(str(before_at))
        except (TypeError, ValueError):
            raise ValueError("invalid_cursor") from None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("invalid_cursor")
        cursor = parsed.astimezone(timezone.utc)
    return cursor


async def run_window(*, hours=24, limit=50, before_at=None, before_id=None, now=None):
    """Authorized runs in the rolling window, newest first, with a stable cursor.

    Visibility is the canonical task's own; the runs of an invisible task never
    enter the page even when their receipt row exists.
    """
    cursor_at = _validate(hours, limit, before_at, before_id)
    end = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    start = end - timedelta(hours=hours)
    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        query = (
            select(TaskRun, Task)
            .join(Task, and_(Task.tenant_id == TaskRun.tenant_id, Task.id == TaskRun.task_id))
            .where(
                TaskRun.tenant_id == identity[0],
                TaskRun.admitted_inputs_encrypted != "",
                task_service.visibility(identity[1], identity[2]),
                TaskRun.effective_at >= start,
                TaskRun.effective_at <= end,
            )
        )
        if cursor_at is not None:
            query = query.where(
                (TaskRun.effective_at < cursor_at) | ((TaskRun.effective_at == cursor_at) & (TaskRun.id < before_id))
            )
        query = query.order_by(TaskRun.effective_at.desc(), TaskRun.id.desc()).limit(limit + 1)
        rows = list((await session.execute(query)).all()[: limit + 1])
        page = rows[:limit]
        pairs = {(task.id, run.revision) for run, task in page}
        scenarios = await _scenarios_for(session, identity[0], pairs)
        items = []
        for run, task in page:
            result = _permitted_result(run.result)
            coverage = (result or {}).get("coverage")
            observed, counted_steps = _observed(result)
            origin = "manual" if run.trigger_id is None else "schedule"
            items.append(
                {
                    "run_id": run.id,
                    "task_id": task.id,
                    "title": task_service.project(task).title,
                    "href": f"/tasks/{task.id}",
                    "at": run.effective_at.astimezone(timezone.utc).isoformat(timespec="seconds"),
                    "origin": origin,
                    "origin_label": ORIGIN_LABELS[origin],
                    "source": task.recurrence_source,
                    "source_label": SOURCE_LABELS.get(task.recurrence_source, task.recurrence_source),
                    "revision": run.revision,
                    "scenario": _bound_scenario(scenarios.get((task.id, run.revision), [])),
                    "job_id": run.job_id,
                    "status": run.status,
                    "outcome": _outcome(run.status, coverage),
                    "outcome_label": STATUS_LABELS.get(_outcome(run.status, coverage), run.status),
                    "coverage": coverage,
                    "code": (result or {}).get("code"),
                    "observed": observed,
                    "counted_steps": counted_steps,
                    "steps": (result or {}).get("steps"),
                    "occurrence_at": run.occurrence_at.isoformat() if run.occurrence_at else None,
                }
            )
        next_cursor = None
        if len(rows) > limit:
            last_run = rows[limit - 1][0]
            next_cursor = {"before_at": last_run.effective_at.isoformat(), "before_id": last_run.id}
        return {
            "items": items,
            "hours": hours,
            "from": start.isoformat(timespec="seconds"),
            "to": end.isoformat(timespec="seconds"),
            "limit": limit,
            "next_cursor": next_cursor,
        }


__all__ = ["run_window"]
