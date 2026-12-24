"""Authorized task predicates (P22-T18) applied before any pagination.

Every predicate is resolved in SQL, so a page is a page of *matching* rows: a
filter can never be satisfied by rows that a later step adds or drops. Scope
(mine/team) stays an independent axis; «Все» simply means no predicates.

The module reads the canonical task only. It never copies rows, never widens
visibility and never replaces the per-item projection used by the API.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Date, and_, cast, exists, func, or_, select

from app.core.database import async_session_maker
from app.models.planner import Task, TaskDecision, TaskDecisionLink, TaskTrigger
from app.services.planner.canonical_tasks import task_service
from app.types import ActionType

FILTERS = ("today", "scheduled", "overdue", "important", "commitments", "decisions", "closed")
FILTER_LABELS = {
    "today": "Сегодня",
    "scheduled": "По расписанию",
    "overdue": "Просроченные",
    "important": "Важные",
    "commitments": "Договорённости",
    "decisions": "Ждут решения",
    "closed": "Закрытые",
}
OPEN_STATUSES = ("todo", "in_progress")
STATUSES = ("todo", "in_progress", "done", "cancelled")
IMPORTANT_PRIORITIES = ("high", "critical")
SCOPES = ("mine", "team", None)
PAGE_LIMIT = 100


def parse_filters(values) -> tuple[str, ...]:
    """Strict, order-stable filter names; unknown or duplicated values refuse."""
    if values is None:
        return ()
    if isinstance(values, str):
        values = values.split(",")
    result = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError("invalid_task_filter")
        name = value.strip()
        if not name:
            continue
        if name not in FILTERS or name in result:
            raise ValueError("invalid_task_filter")
        result.append(name)
    return tuple(result)


def _zone(timezone_name):
    if timezone_name is None:
        timezone_name = "UTC"
    if not isinstance(timezone_name, str) or not timezone_name.strip():
        raise ValueError("invalid_task_timezone")
    try:
        return ZoneInfo(timezone_name.strip())
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("invalid_task_timezone") from None


def day_bounds(timezone_name="UTC", *, now=None):
    """Workspace-local day: the only boundary used for «Сегодня» and «Просроченные».

    Returns the all-day date plus the aware UTC range of that local day, so a
    database timestamp and a date-only deadline are compared on one calendar.
    """
    zone = _zone(timezone_name)
    local_now = (now or datetime.now(zone)).astimezone(zone)
    today = local_now.date()
    start = datetime.combine(today, time.min, tzinfo=zone)
    end = start + timedelta(days=1)
    return today, start, end


def default_task_visibility(*, now=None):
    """Keep today's completions in default views, in the workspace display timezone."""
    from app.models import Tenant

    zone = func.coalesce(
        select(Tenant.timezone).where(Tenant.id == Task.tenant_id).correlate(Task).scalar_subquery(), "UTC"
    )
    return or_(
        Task.status.in_(OPEN_STATUSES),
        and_(
            Task.status == "done",
            cast(func.timezone(zone, Task.completed_at), Date) == cast(func.timezone(zone, now or func.now()), Date),
        ),
    )


def _open():
    return Task.status.in_(OPEN_STATUSES)


def _enabled_trigger(*extra):
    return exists(
        select(TaskTrigger.id).where(
            TaskTrigger.tenant_id == Task.tenant_id,
            TaskTrigger.task_id == Task.id,
            TaskTrigger.enabled.is_(True),
            *extra,
        )
    )


def approved_commitment():
    """A generic accepted action or document decision does not establish a commitment."""
    from app.services.communications.commitments import approved_commitment_commands

    return (
        approved_commitment_commands()
        .where(
            TaskDecisionLink.tenant_id == Task.tenant_id,
            TaskDecisionLink.task_id == Task.id,
        )
        .exists()
    )


def _pending_decision(now):
    return exists(
        select(TaskDecision.id).where(
            TaskDecision.tenant_id == Task.tenant_id,
            TaskDecision.task_id == Task.id,
            TaskDecision.outcome.is_(None),
            TaskDecision.expires_at > now,
        )
    )


def predicates(filters, *, today: date, start_utc: datetime, end_utc: datetime, now: datetime):
    """One SQL condition per active filter; several filters are ANDed."""
    conditions = []
    for name in filters:
        if name == "today":
            conditions.append(
                or_(
                    Task.due_date == today,
                    and_(Task.due_at.is_not(None), Task.due_at >= start_utc, Task.due_at < end_utc),
                    and_(
                        Task.completed_at.is_not(None),
                        Task.completed_at >= start_utc,
                        Task.completed_at < end_utc,
                    ),
                    _enabled_trigger(TaskTrigger.next_due_at < end_utc),
                )
            )
        elif name == "scheduled":
            conditions.append(_enabled_trigger())
        elif name == "overdue":
            # A date-only deadline expires after that whole day; a timed one at
            # its instant. Open work only — a closed task is not «Просроченные».
            conditions.append(
                and_(
                    _open(),
                    or_(Task.due_date < today, and_(Task.due_at.is_not(None), Task.due_at < now)),
                )
            )
        elif name == "important":
            conditions.append(
                and_(
                    _open(),
                    or_(
                        Task.priority.in_(IMPORTANT_PRIORITIES),
                        and_(Task.due_at >= start_utc, Task.due_at < end_utc + timedelta(days=1)),
                        and_(Task.due_at.is_(None), Task.due_date.between(today, today + timedelta(days=1))),
                    ),
                )
            )
        elif name == "commitments":
            conditions.append(and_(_open(), approved_commitment()))
        elif name == "decisions":
            conditions.append(_pending_decision(now))
        elif name == "closed":
            conditions.append(Task.status.in_(("done", "cancelled")))
        else:
            raise ValueError("invalid_task_filter")
    return tuple(conditions)


def deadline_pressure(row, today, zone):
    day = row.due_at.astimezone(zone).date() if row.due_at else row.due_date
    return row.status in OPEN_STATUSES and day is not None and today <= day <= today + timedelta(days=1)


def _annotations(row, *, today, now):
    open_task = row.status in OPEN_STATUSES
    due = row.due_at or row.due_date
    overdue = bool(
        open_task
        and due is not None
        and ((row.due_date is not None and row.due_date < today) or (row.due_at is not None and row.due_at < now))
    )
    return {
        "overdue": overdue,
        "important": open_task and (row.priority in IMPORTANT_PRIORITIES or deadline_pressure(row, today, now.tzinfo)),
        "deadline_pressure": deadline_pressure(row, today, now.tzinfo),
    }


async def _trigger_cursors(session, tenant_id, task_ids):
    if not task_ids:
        return {}
    rows = await session.execute(
        select(TaskTrigger.task_id, TaskTrigger.next_due_at, TaskTrigger.cron_expression).where(
            TaskTrigger.tenant_id == tenant_id,
            TaskTrigger.task_id.in_(tuple(task_ids)),
            TaskTrigger.enabled.is_(True),
        )
    )
    return {task_id: {"next_due_at": next_due_at, "cron": cron} for task_id, next_due_at, cron in rows}


async def task_page(
    *,
    scope=None,
    filters=(),
    before_id=None,
    limit=50,
    status=None,
    timezone_name=None,
    now=None,
):
    """One authorized page with every active predicate applied before the cursor.

    `scope` filters ownership/visibility only; `filters` never change the scope
    and the scope never changes which predicates apply.
    """
    if scope not in SCOPES:
        raise ValueError("invalid_scope")
    if status is not None and status not in STATUSES:
        raise ValueError("invalid_task_status")
    names = parse_filters(filters)
    if type(limit) is not int or not 1 <= limit <= PAGE_LIMIT:
        raise ValueError("invalid_page")
    if before_id is not None and (type(before_id) is not int or before_id <= 0):
        raise ValueError("invalid_page")

    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        if timezone_name is None:
            from app.models import Tenant

            timezone_name = (await session.scalar(select(Tenant.timezone).where(Tenant.id == identity[0]))) or "UTC"
        today, start_utc, end_utc = day_bounds(timezone_name, now=now)
        now_utc = (now or datetime.now(start_utc.tzinfo)).astimezone(start_utc.tzinfo)
        conditions = predicates(names, today=today, start_utc=start_utc, end_utc=end_utc, now=now_utc)
        query = select(Task).where(
            Task.tenant_id == identity[0],
            task_service.visibility(identity[1], identity[2]),
        )
        query = task_service.filter_list(query, identity, scope)
        if status is not None:
            query = query.where(Task.status == status)
        if conditions:
            query = query.where(*conditions)
        if before_id is not None:
            query = query.where(Task.id < before_id)
        rows = list(
            (
                await session.scalars(
                    query.order_by(Task.id.desc()).limit(limit + 1).execution_options(populate_existing=True)
                )
            ).all()
        )
        page_rows = rows[:limit]
        items = await task_service.project_for_actor(page_rows, session, identity) if page_rows else []
        cursors = await _trigger_cursors(session, identity[0], [item.id for item in items])
        projected = [
            {
                **item.model_dump(),
                **_annotations(item, today=today, now=now_utc),
                "scheduled_at": (cursors.get(item.id) or {}).get("next_due_at"),
                "schedule_cron": (cursors.get(item.id) or {}).get("cron"),
            }
            for item in items
        ]
        return {
            "items": projected,
            "scope": scope,
            "filters": list(names),
            "labels": [FILTER_LABELS[name] for name in names],
            "today": today.isoformat(),
            "limit": limit,
            "next_before_id": rows[limit - 1].id if len(rows) > limit else None,
        }


async def scheduled_in_range(session, identity, *, start_utc, end_utc, limit=50):
    """Enabled canonical schedules due inside the range, including a pending
    occurrence that has no run row yet: the schedule is the source of truth."""
    if type(limit) is not int or not 1 <= limit <= PAGE_LIMIT:
        raise ValueError("invalid_page")
    rows = await session.execute(
        select(Task, TaskTrigger.next_due_at)
        .join(
            TaskTrigger,
            and_(
                TaskTrigger.tenant_id == Task.tenant_id,
                TaskTrigger.task_id == Task.id,
            ),
        )
        .where(
            Task.tenant_id == identity[0],
            task_service.visibility(identity[1], identity[2]),
            Task.status.in_(OPEN_STATUSES),
            Task.recurrence_source != "calendar",
            Task.paused_at.is_(None),
            TaskTrigger.enabled.is_(True),
            TaskTrigger.next_due_at >= start_utc,
            TaskTrigger.next_due_at < end_utc,
        )
        .order_by(TaskTrigger.next_due_at, Task.id)
        .limit(limit)
    )
    return [
        {"task_id": task.id, "title": task_service.project(task).title, "next_due_at": next_due_at}
        for task, next_due_at in rows
    ]


async def canonical_deadlines_in_range(
    session,
    identity,
    *,
    first_day: date,
    next_day: date,
    start_utc: datetime,
    end_utc: datetime,
    exclude_task_ids: set[int] | tuple[int, ...] = (),
    include_closed: bool = False,
    limit: int = 50,
):
    """Canonical task deadlines in range, excluding calendar-owned rows (`recurrence_source == 'calendar'`).

    When ``include_closed`` is true, completed/cancelled tasks whose completion
    (or fallback due) date falls in range are returned too, so calendar views
    can mark completion days distinctly. Never duplicates Google/Yandex events
    or mapped legacy planner rows.
    """
    if type(limit) is not int or not 1 <= limit <= PAGE_LIMIT:
        raise ValueError("invalid_page")
    date_match = or_(
        and_(Task.due_date.is_not(None), Task.due_date >= first_day, Task.due_date < next_day),
        and_(Task.due_at.is_not(None), Task.due_at >= start_utc, Task.due_at < end_utc),
    )
    if include_closed:
        closed_match = and_(
            Task.status.in_(("done", "cancelled")),
            or_(
                and_(Task.completed_at.is_not(None), Task.completed_at >= start_utc, Task.completed_at < end_utc),
                and_(Task.completed_at.is_(None), date_match),
            ),
        )
        eligibility = or_(and_(Task.status.in_(OPEN_STATUSES), date_match), closed_match)
    else:
        eligibility = and_(Task.status.in_(OPEN_STATUSES), date_match)
    query = select(Task, approved_commitment().label("is_commitment")).where(
        Task.tenant_id == identity[0],
        task_service.visibility(identity[1], identity[2]),
        Task.recurrence_source != "calendar",
        eligibility,
    )
    excluded = tuple(sorted({int(tid) for tid in exclude_task_ids if type(tid) is int and tid > 0}))
    if excluded:
        query = query.where(Task.id.notin_(excluded))
    rows = list((await session.execute(query.order_by(Task.id.desc()).limit(limit))).all())
    results = []
    for task, is_commitment in rows:
        if task.status in ("done", "cancelled"):
            when = task.completed_at or task.due_at or task.due_date
        else:
            when = task.due_at or task.due_date
        if when is None:
            continue
        results.append(
            {
                "task_id": task.id,
                "title": task_service.project(task).title,
                "when": when,
                "is_commitment": bool(is_commitment),
                "status": task.status,
                "priority": task.priority,
            }
        )
    return results


__all__ = [
    "canonical_deadlines_in_range",
    "FILTERS",
    "FILTER_LABELS",
    "day_bounds",
    "parse_filters",
    "predicates",
    "scheduled_in_range",
    "task_page",
]
