"""Today display policy. No scheduler, approval or task mutation is invoked."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

PRIORITIES = {"critical": (0, "Критический"), "high": (1, "Высокий"), "medium": (2, "Обычный"), "low": (3, "Низкий")}
# Scheduled admission alone is not execution: pending/skipped/cancelled work never ran.
EXECUTED_RUN_STATUSES = ("running", "done", "failed", "unknown")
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
    last_status = getattr(row, "last_run_status", None)
    last_by_schedule = bool(getattr(row, "last_run_by_schedule", False))
    scheduled_status = getattr(row, "last_scheduled_run_status", None)
    if scheduled_status is None and last_by_schedule:
        scheduled_status = last_status
    # Scheduled history keeps the plan visible; only the latest overall run
    # can mark it completed. Pending/skipped/cancelled admissions never ran.
    scheduled_executed = scheduled_status in EXECUTED_RUN_STATUSES
    last_by_schedule = last_by_schedule and last_status in EXECUTED_RUN_STATUSES
    today = now.date()
    late = (due_at < now if due_at else due_day < today) if due_day else False
    if (
        status in {"cancelled", "done"}
        or recurring
        and not paused
        and cron
        and not getattr(row, "trigger_enabled", False)
        and not (getattr(row, "series_exhausted", False) and scheduled_executed)
    ):
        return None
    if getattr(row, "series_exhausted", False) and not scheduled_executed:
        return None
    if cron and not recurrence and late and not scheduled_executed:
        return None
    if recurrence:
        from app.services.planner.recurrence import parse_rule

        try:
            rule = parse_rule(recurrence, timed=due_at is not None)
            until = rule.until
            if not scheduled_executed and (
                (until is not None and until < (now if isinstance(until, datetime) else today))
                or (rule.count is not None and getattr(row, "occurrence_index", 0) >= rule.count)
            ):
                return None
        except (TypeError, ValueError):
            # A malformed/unresolvable recurrence must never convert into an overdue task.
            pass
    next_due = _local(getattr(row, "trigger_next", None), now)
    scheduled_active_plan = bool(recurring and scheduled_executed)
    bucket = (
        "snoozed"
        if paused
        else (
            "overdue"
            if late and not recurring
            else (
                "today"
                if due_day == today or (next_due and next_due.date() == today) or scheduled_active_plan
                else "current"
            )
        )
    )
    priority = str(getattr(row, "priority", "medium"))
    rank, label = PRIORITIES.get(priority, (4, "Не указан"))
    deadline = due_at.strftime("%d.%m, %H:%M") if due_at else due_day.strftime("%d.%m.%Y") if due_day else ""
    deadline_at = due_at or (datetime.combine(due_day, time.max, tzinfo=now.tzinfo) if due_day else None)
    last = RUN_STATES.get(last_status)
    schedule_run_done = bool(recurring and last_by_schedule and last_status == "done")
    visibility = str(getattr(row, "visibility", "private") or "private")
    return {
        "agenda_bucket": bucket,
        "priority": priority,
        "priority_label": label,
        "priority_rank": rank,
        "deadline_label": deadline,
        "deadline_sort": deadline_at.timestamp() if deadline_at else 253402300799,
        "recurring": recurring,
        "last_run_label": last or "Запусков пока нет",
        "last_run_exists": last is not None,
        "last_run_by_schedule": last_by_schedule,
        "schedule_run_done": schedule_run_done,
        "next_run_label": next_due.strftime("%d.%m, %H:%M") if next_due else "",
        "is_urgent": not paused and (bucket == "overdue" or rank <= 1),
        "task_status": status,
        "is_paused": bool(paused),
        "visibility": visibility,
        "is_team": visibility in {"shared", "workspace"},
        "can_complete": bool(getattr(row, "may_complete", False) and not paused),
        "task_version": getattr(row, "version", 0),
        "can_delegate": bool(getattr(row, "delegable", False) and not paused),
        "has_scenario": bool(getattr(row, "has_scenario", False)),
        "run_revision": getattr(row, "run_revision", None),
        "active_run": getattr(row, "active_run", None),
        "can_run": bool(getattr(row, "has_scenario", False) and not paused and status in {"todo", "in_progress"}),
        "canonical": bool(getattr(row, "canonical_task", False)),
        "setup_draft": bool(getattr(row, "setup_draft", False)),
        "can_resume_setup": bool(getattr(row, "can_resume_setup", False)),
    }


def pack_agenda(items, states, limit=5, include_hidden=False):
    """One row per source item, explicit snooze separate from close and read."""
    groups = {key: [] for key in ("today", "overdue", "current", "snoozed", "completed")}
    for item in items:
        if item.get("is_done"):
            groups["completed"].append(item)
            continue
        key = item.get("item_key")
        state = states.get(key, {}).get("state")
        if state == "dismissed":
            if include_hidden:
                groups.setdefault("dismissed", []).append({**item, "actor_state": state})
            continue
        if state == "snoozed":
            bucket = "snoozed"
        elif item.get("agenda_bucket") == "snoozed" or item.get("is_paused"):
            # Task-level pause is not a personal recovery disposition; it must not
            # claim the personal snooze group or its bounded slots.
            continue
        else:
            bucket = item.get("agenda_bucket", "today")
        if bucket not in groups:
            continue
        groups[bucket].append({**item, "actor_state": state})
    for bucket, rows in groups.items():
        if bucket == "completed":
            groups[bucket] = sorted(rows, key=lambda r: (-r.get("completed_sort", 0), r.get("id", 0)))[:limit]
            continue
        rows.sort(
            key=lambda r: (
                r.get("priority_rank", 4),
                r.get("deadline_sort", 253402300799),
                r.get("time_label") or "99:99",
                r.get("id", 0),
            )
        )
        groups[bucket] = rows[:limit]
    return groups


async def decorate_tasks(session, rows, identity, *, now):
    """Batch metadata only for already authorized canonical tasks; no artifact bodies."""
    from sqlalchemy import func, select

    from app.models.planner import Task, TaskPlanRevision, TaskRun, TaskTrigger
    from app.services.planner.canonical_tasks import task_service
    from app.services.task_chat import task_chat_service
    from app.services.task_editor_drafts import setup_draft_affordances
    from app.services.task_execution_plans import execution_plan_service, validate_plan_payer
    from app.services.task_run_worker import validate_runtime_plan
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
            TaskRun.trigger_id,
            func.row_number()
            .over(partition_by=TaskRun.task_id, order_by=(TaskRun.created_at.desc(), TaskRun.id.desc()))
            .label("n"),
        )
        .where(TaskRun.tenant_id == tenant_id, TaskRun.task_id.in_(task_ids))
        .subquery()
    )
    last_rows = (
        await session.execute(select(ordered.c.task_id, ordered.c.status, ordered.c.trigger_id).where(ordered.c.n == 1))
    ).all()
    last = {tid: status for tid, status, _ in last_rows}
    latest_scheduled = {tid: trigger_id is not None for tid, _, trigger_id in last_rows}
    scheduled_ordered = (
        select(
            TaskRun.task_id,
            TaskRun.status,
            func.row_number()
            .over(partition_by=TaskRun.task_id, order_by=(TaskRun.created_at.desc(), TaskRun.id.desc()))
            .label("n"),
        )
        .where(
            TaskRun.tenant_id == tenant_id,
            TaskRun.task_id.in_(task_ids),
            TaskRun.trigger_id.is_not(None),
        )
        .subquery()
    )
    scheduled_rows = (
        await session.execute(
            select(scheduled_ordered.c.task_id, scheduled_ordered.c.status).where(scheduled_ordered.c.n == 1)
        )
    ).all()
    last_scheduled = {tid: status for tid, status in scheduled_rows}
    plans = dict(
        (
            await session.execute(
                select(TaskPlanRevision.task_id, func.max(TaskPlanRevision.revision))
                .where(TaskPlanRevision.tenant_id == tenant_id, TaskPlanRevision.task_id.in_(task_ids))
                .group_by(TaskPlanRevision.task_id)
            )
        ).all()
    )
    may_update = task_service.action_allowed(identity, ActionType.UPDATE)
    editable = {
        row.id
        for row in rows
        if may_update and row.status in {"todo", "in_progress"} and await task_service._can_edit(session, row, identity)
    }
    done_ids = [row.id for row in rows if row.status == "done"]
    successors = (
        set(
            (
                await session.scalars(
                    select(Task.previous_occurrence_id).where(
                        Task.tenant_id == tenant_id, Task.previous_occurrence_id.in_(done_ids)
                    )
                )
            ).all()
        )
        if done_ids
        else set()
    )
    reopenable = {
        row.id
        for row in rows
        if may_update
        and row.status == "done"
        and not row.recurrence
        and row.recurrence_source == "planner"
        and row.id not in triggers
        and row.id not in successors
        and await task_service._can_edit(session, row, identity)
    }
    from app.services.workspace.task_hub import _active_runs, _task_scenarios

    drafts, chat_available = await setup_draft_affordances(
        session, identity, rows, planned_ids=plans, editable_ids=editable
    )
    scenarios = await _task_scenarios(session, identity, task_ids)
    active_runs = await _active_runs(session, task_ids)
    details = {}
    for row in rows:
        trigger = triggers.get(row.id)
        can_edit = row.id in editable
        sc_info = scenarios.get(row.id, {})
        has_scenario = bool(sc_info.get("has_scenario", False))
        run_revision = sc_info.get("run_revision") if can_edit and not row.paused_at else None
        delegable = False
        if row.id in plans and can_edit and not row.paused_at:
            # Read the true published revision; a redacted display/preview is not a credential pin.
            # This service reads the plan and its present ACLs. No run, reservation or action is created.
            try:
                chat = await task_chat_service.open_task_chat(row.id, session=session)
                if chat.available and chat.delegation:
                    loaded = await execution_plan_service.load_for_admission(row.id, plans[row.id], session=session)
                    validate_runtime_plan(loaded.plan)
                    payer = await validate_plan_payer(session, loaded.plan, identity[1])
                    delegable = bool(loaded.plan.steps) and payer == loaded.payer_user_id
            except (ValueError, PermissionError, LookupError):
                pass
        exhausted = False
        if row.recurrence and row.recurrence_source == "planner":
            past = (
                row.due_at < now
                if row.due_at is not None
                else row.due_date and row.due_date < now.astimezone(ZoneInfo(row.timezone)).date()
            )
            if past:
                try:
                    # Exactly the canonical series clock (COUNT, UNTIL, DST and original anchor).
                    # Merely determining the successor cannot create or complete an occurrence.
                    _, following = task_service.following_occurrence(row, now)
                    exhausted = following is None
                except (ValueError, TypeError):
                    pass
        details[row.id] = dict(
            series_exhausted=exhausted,
            trigger_exists=trigger is not None,
            trigger_enabled=bool(trigger and trigger.enabled),
            trigger_next=trigger.next_due_at if trigger else None,
            last_run_status=last.get(row.id),
            last_run_by_schedule=latest_scheduled.get(row.id, False),
            last_scheduled_run_status=last_scheduled.get(row.id),
            occurrence_index=row.occurrence_index,
            may_complete=can_edit,
            may_reopen=row.id in reopenable,
            delegable=delegable,
            has_scenario=has_scenario,
            run_revision=run_revision,
            active_run=active_runs.get(row.id),
            setup_draft=row.id in drafts,
            can_resume_setup=row.id in drafts and chat_available,
        )
    return details


async def other_workspace_priorities(request, *, now=None):
    """No workspace switch, source bodies or agent call. Return a few permitted deadlines."""
    from sqlalchemy import DateTime, case, cast, exists, func, or_, select

    from app.core.database import async_session_maker
    from app.models import Tenant
    from app.models.planner import Task, TaskTrigger
    from app.models.planner.today_result_read import today_task_dispositions as state
    from app.services.planner.canonical_tasks import task_service
    from app.services.workspace.task_queries import day_bounds
    from app.services.workspace.today_feed import personal_workspace_member, personal_workspaces

    now = now or datetime.now(timezone.utc)
    spaces, truncated = await personal_workspaces(request)
    partial = bool(truncated)
    out = []
    for wid, name in spaces:
        if wid == getattr(request.state, "tenant_id", None):
            continue
        try:
            async with (
                async_session_maker() as session,
                session.begin(),
                personal_workspace_member(session, request, wid) as identity,
            ):
                tz = await session.scalar(select(Tenant.timezone).where(Tenant.id == wid))
                day, _, _ = day_bounds(tz or "UTC", now=now)
                late = func.coalesce(or_(Task.due_at < now, Task.due_date < day), False)
                snoozed = exists(
                    select(state.c.task_id).where(
                        state.c.tenant_id == wid,
                        state.c.user_id == identity[1],
                        state.c.task_id == Task.id,
                        or_(state.c.dismissed.is_(True), state.c.snoozed_until > now),
                    )
                )
                # Recurring/trigger-backed tasks must never be qualified as overdue.
                # The full recurring schedule stays in its own workspace agenda.
                scheduled = exists(
                    select(TaskTrigger.id).where(TaskTrigger.tenant_id == wid, TaskTrigger.task_id == Task.id)
                )
                # Keep the same instant (the following local midnight for an all-day task)
                # for both per-workspace selection and the final cross-workspace sort.
                deadline = func.coalesce(
                    Task.due_at, func.timezone(tz or "UTC", cast(Task.due_date, DateTime) + timedelta(days=1))
                ).label("deadline")
                q = select(Task.id, Task.title_encrypted, Task.priority, deadline, late.label("late")).where(
                    Task.tenant_id == wid,
                    task_service.visibility(identity[1], identity[2]),
                    Task.status.in_(("todo", "in_progress")),
                    Task.paused_at.is_(None),
                    Task.recurrence.is_(None),
                    Task.recurrence_source == "planner",
                    ~scheduled,
                    ~snoozed,
                    or_(late, Task.priority.in_(("high", "critical"))),
                )
                q = task_service.filter_list(q, identity, "mine").order_by(
                    late.desc(),
                    case({k: v[0] for k, v in PRIORITIES.items()}, value=Task.priority, else_=4),
                    deadline.asc().nulls_last(),
                    Task.id,
                )
                for tid, title, priority, due, is_late in (await session.execute(q.limit(3))).all():
                    out.append(
                        {
                            "workspace_id": wid,
                            "workspace_label": name,
                            "task_id": tid,
                            "title": str(title or f"Задача #{tid}")[:140],
                            "late": bool(is_late),
                            "rank": PRIORITIES.get(priority, (4, ""))[0],
                            "due_order": due,
                        }
                    )
        except PermissionError:
            continue
        except Exception:
            partial = True
    out.sort(
        key=lambda x: (
            not x["late"],
            x["rank"],
            x["due_order"] is None,
            x["due_order"],
            x["workspace_id"],
            x["task_id"],
        )
    )
    return {"items": out[:5], "partial": partial}


async def may_open_task(request, workspace_id, task_id, *, result_id=None):
    """Re-read membership + task visibility immediately before explicit navigation."""
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.models.planner import Task
    from app.services.planner.canonical_tasks import task_service
    from app.services.workspace.today_feed import personal_workspace_member

    try:
        async with (
            async_session_maker() as session,
            session.begin(),
            personal_workspace_member(session, request, workspace_id) as identity,
        ):
            if result_id is not None:
                # A visible task alone is not permission to open another space's selected artifact.
                from app.services.workspace.today_feed import _can_show, _candidates

                candidate = (await session.execute(_candidates(identity, run_id=result_id))).first()
                return bool(
                    candidate and candidate[0].task_id == task_id and await _can_show(session, candidate[0], identity)
                )
            return bool(
                await session.scalar(
                    select(Task.id).where(
                        Task.tenant_id == workspace_id,
                        Task.id == task_id,
                        task_service.visibility(identity[1], identity[2]),
                    )
                )
            )
    except PermissionError:
        return False
