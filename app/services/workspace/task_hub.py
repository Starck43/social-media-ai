"""Read-time unified Tasks hub: one list and one card over the canonical task.

The hub never copies task or run state and never starts work. Every mutation goes
through the owning service (planner aggregate, execution plan, run admission,
decision, deletion); this module only projects what those services authorize for
the current actor.
"""

from __future__ import annotations

from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.permissions import get_current_user, has_permission
from app.models.identity.user import User
from app.models.planner import Task, TaskParticipant, TaskRun, TaskTrigger
from app.models.tenancy.tenant_user import TenantUser
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.contracts import TaskOut
from app.types import ActionType

PAGE_SIZE = 50
SCOPES = ("mine", "team")
OPEN_STATUSES = ("todo", "in_progress")
STATUS_LABELS = {"todo": "К выполнению", "in_progress": "В работе", "done": "Готово", "cancelled": "Отменено"}
PRIORITY_LABELS = {"low": "Низкий", "medium": "Обычный", "high": "Высокий", "critical": "Критический"}
VISIBILITY_LABELS = {"private": "Личная", "shared": "Для команды", "workspace": "Всем в пространстве"}
RUN_STATUS_LABELS = {
    "pending": "в очереди",
    "running": "выполняется",
    "done": "результат готов",
    "failed": "ошибка",
    "cancelled": "отменено",
    "unknown": "статус уточняется",
}


def can_manage_tasks() -> bool:
    return has_permission(get_current_user(), "plannertask", ActionType.UPDATE)


def _deadline_fields(row: TaskOut) -> dict:
    """Round-trip a timed deadline in the same zone as the edit form."""
    from zoneinfo import ZoneInfo

    local = row.due_at.astimezone(ZoneInfo(row.timezone)) if row.due_at else None
    return {
        "due_input": local.date().isoformat() if local else str(row.due_date or ""),
        "due_time_input": local.strftime("%H:%M") if local else "",
    }


def _labels(row: TaskOut) -> dict:
    return {
        "status_label": STATUS_LABELS.get(row.status, row.status),
        "priority_label": PRIORITY_LABELS.get(row.priority, row.priority),
        "visibility_label": VISIBILITY_LABELS.get(row.visibility, row.visibility),
    }


async def _latest_runs(session, task_ids) -> dict[int, dict]:
    """Newest receipt per listed task, bounded by the page size."""
    if not task_ids:
        return {}
    rows = await session.scalars(
        select(TaskRun)
        .where(TaskRun.task_id.in_(tuple(task_ids)))
        .distinct(TaskRun.task_id)
        .order_by(TaskRun.task_id, TaskRun.id.desc())
    )
    latest: dict[int, dict] = {}
    for run in rows:
        latest[run.task_id] = {
            "run_id": run.id,
            "status": run.status,
            "status_label": RUN_STATUS_LABELS.get(run.status, run.status),
        }
    return latest


async def _next_runs(session, task_ids) -> dict[int, object]:
    if not task_ids:
        return {}
    rows = await session.scalars(
        select(TaskTrigger).where(TaskTrigger.task_id.in_(tuple(task_ids)), TaskTrigger.enabled)
    )
    return {row.task_id: row.next_due_at for row in rows if row.next_due_at is not None}


async def _delegable(session, task_ids) -> set[int]:
    """Resolve T14 delegation for the cards on this page."""
    from app.services.task_chat import task_chat_service

    eligible = set()
    for task_id in task_ids:
        action = await task_chat_service.open_task_chat(task_id, session=session)
        if action.reason == "ai_chat_denied":
            return set()
        if action.available and action.delegation:
            eligible.add(task_id)
    return eligible


async def _task_scenarios(session, identity, task_ids) -> dict[int, dict]:
    """Inspect latest task plan revisions to expose attached scenarios and manual launch revisions."""
    if not task_ids:
        return {}
    try:
        from app.models.agent_scenario import AgentScenario
        from app.models.planner import TaskPlanRevision
        from app.services.task_plan import _decode

        rows = list(
            await session.scalars(
                select(TaskPlanRevision)
                .where(
                    TaskPlanRevision.tenant_id == identity[0],
                    TaskPlanRevision.task_id.in_(tuple(task_ids)),
                )
                .order_by(TaskPlanRevision.task_id, TaskPlanRevision.revision.desc())
            )
        )
    except Exception:
        return {}

    latest_by_task: dict[int, object] = {}
    for row in rows:
        t_id = getattr(row, "task_id", None)
        if isinstance(t_id, int) and t_id not in latest_by_task:
            latest_by_task[t_id] = row

    if not latest_by_task:
        return {}

    scenario_ids: set[int] = set()
    decoded_by_task: dict[int, tuple[object, list]] = {}
    for t_id, plan in latest_by_task.items():
        try:
            steps = _decode(getattr(plan, "steps", None) or [])
        except Exception:
            steps = []
        decoded_by_task[t_id] = (plan, steps)
        for step in steps:
            if getattr(step, "kind", None) == "scenario" and getattr(step, "reference_id", None):
                scenario_ids.add(int(step.reference_id))

    scenario_names: dict[int, str] = {}
    if scenario_ids:
        try:
            sc_rows = await session.scalars(
                select(AgentScenario).where(
                    AgentScenario.tenant_id == identity[0],
                    AgentScenario.id.in_(tuple(scenario_ids)),
                )
            )
            for sc in sc_rows:
                if getattr(sc, "id", None) and getattr(sc, "name", None):
                    scenario_names[int(sc.id)] = str(sc.name)
        except Exception:
            pass

    result: dict[int, dict] = {}
    for t_id, (plan, steps) in decoded_by_task.items():
        scenario_step = next((step for step in steps if getattr(step, "kind", None) == "scenario"), None)
        enabled_steps = [step for step in steps if getattr(step, "enabled", False)]
        runnable = getattr(plan, "status", None) == "published" and bool(enabled_steps)
        has_scenario = scenario_step is not None or runnable
        ref_id = (
            int(scenario_step.reference_id)
            if (scenario_step and getattr(scenario_step, "reference_id", None))
            else None
        )
        sc_name = (
            (scenario_names.get(ref_id) if ref_id else None)
            or (getattr(scenario_step, "title", "") if scenario_step else "")
            or ""
        )
        result[t_id] = {
            "has_scenario": bool(has_scenario),
            "scenario_name": sc_name,
            "run_revision": int(plan.revision) if runnable and getattr(plan, "revision", None) else None,
        }
    return result


def _validate_task_query(*, scope="mine", status="open", priority=None, before_id=None):
    if (
        scope not in SCOPES
        or status not in {"all", "open", *STATUS_LABELS}
        or (priority is not None and priority not in PRIORITY_LABELS)
    ):
        raise ValueError("invalid_task_query")
    if before_id is not None and (type(before_id) is not int or before_id <= 0):
        raise ValueError("invalid_task_query")


def _apply_task_filters(query, identity, *, scope="mine", status="open", priority=None):
    query = query.where(Task.tenant_id == identity[0], task_service.visibility(identity[1], identity[2]))
    query = task_service.filter_list(query, identity, "team" if scope == "team" else "mine")
    if status == "open":
        query = query.where(Task.status.in_(OPEN_STATUSES))
    elif status != "all":
        query = query.where(Task.status == status)
    if priority is not None:
        query = query.where(Task.priority == priority)
    return query


async def _hydrate_task_items(session, identity, rows) -> list[dict]:
    items = await task_service.project_for_actor(rows, session, identity) if rows else []
    ids = [item.id for item in items]
    latest = await _latest_runs(session, ids)
    next_runs = await _next_runs(session, ids)
    scenarios = await _task_scenarios(session, identity, ids)
    delegable = await _delegable(
        session,
        [
            item.id
            for item in items
            if item.status in OPEN_STATUSES and not scenarios.get(item.id, {}).get("has_scenario", False)
        ],
    )
    editable = {row.id for row in rows if await task_service._can_edit(session, row, identity)}
    return [
        {
            **item.model_dump(),
            **_labels(item),
            "href": f"/web/tasks/{item.id}",
            "latest_run": latest.get(item.id),
            "next_run_at": next_runs.get(item.id),
            "delegable": item.id in delegable,
            "editable": item.id in editable,
            "has_scenario": scenarios.get(item.id, {}).get("has_scenario", False),
            "scenario_name": scenarios.get(item.id, {}).get("scenario_name", ""),
            "run_revision": scenarios.get(item.id, {}).get("run_revision"),
        }
        for item in items
    ]


async def task_list(*, scope="mine", before_id=None, status="open", priority=None):
    """Actor-scoped page of canonical tasks plus their due/run annotations."""
    _validate_task_query(scope=scope, status=status, priority=priority, before_id=before_id)
    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        query = _apply_task_filters(select(Task), identity, scope=scope, status=status, priority=priority)
        if before_id is not None:
            query = query.where(Task.id < before_id)
        rows = list(
            (
                await session.scalars(
                    query.order_by(Task.id.desc()).limit(PAGE_SIZE + 1).execution_options(populate_existing=True)
                )
            ).all()
        )
        page_rows = rows[:PAGE_SIZE]
        return {
            "items": await _hydrate_task_items(session, identity, page_rows),
            "scope": scope,
            "status_filter": status,
            "priority_filter": priority or "",
            "next_before_id": rows[PAGE_SIZE - 1].id if len(rows) > PAGE_SIZE else None,
            "can_team": True,
            "can_manage": can_manage_tasks(),
        }


async def task_cards_by_ids(task_ids, *, scope="mine", status="open", priority=None) -> dict[int, dict]:
    """Hydrate canonical task cards for calendar/detail views with the same actor filters as task_list."""
    _validate_task_query(scope=scope, status=status, priority=priority)
    clean_ids = sorted({int(tid) for tid in task_ids if isinstance(tid, int) and tid > 0})
    if not clean_ids:
        return {}
    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        query = _apply_task_filters(select(Task), identity, scope=scope, status=status, priority=priority).where(
            Task.id.in_(tuple(clean_ids))
        )
        rows = list((await session.scalars(query.execution_options(populate_existing=True))).all())
        cards = await _hydrate_task_items(session, identity, rows)
        return {card["id"]: card for card in cards}


async def pending_decisions(*, perms=None, limit=5):
    """«Ждут моего решения»: the same authorized projection the inbox uses."""
    from app.services.commands import approval_inbox

    try:
        page = await approval_inbox.list_items(limit=limit, status_filter="pending", perms=perms)
    except (PermissionError, LookupError, ValueError):
        # The badge may still show a count from another projection; an
        # unavailable list says so instead of looking like "nothing waits".
        return {"items": [], "total": None}
    return {"items": page.get("items", [])[:limit], "total": len(page.get("items", []))}


async def members(limit=100):
    """Active workspace members who may be named as an assignee."""
    from app.core.tenant_context import current_tenant_id

    tenant_id = current_tenant_id()
    if type(tenant_id) is not int or tenant_id <= 0:
        return []
    async with async_session_maker() as session, session.begin():
        rows = await session.execute(
            select(User.id, User.username)
            .join(TenantUser, TenantUser.user_id == User.id)
            .where(
                TenantUser.tenant_id == tenant_id,
                TenantUser.is_active.is_(True),
                User.is_active.is_(True),
            )
            .order_by(User.username)
            .limit(limit)
        )
        return [{"id": user_id, "username": username} for user_id, username in rows]


async def create_task(
    *,
    title,
    description="",
    due_at=None,
    due_date=None,
    timezone_name="UTC",
    assignee_id=None,
    priority="medium",
    visibility="private",
    origin=None,
    origin_id=None,
    boundary="cloud",
    thread_id=None,
    session=None,
):
    """Canonical creation. A saved task is work to do, never an immediate run."""
    from app.services.workspace.task_surface import quick_origin

    if session is None:
        async with async_session_maker() as owned_session, owned_session.begin():
            return await create_task(
                title=title,
                description=description,
                due_at=due_at,
                due_date=due_date,
                timezone_name=timezone_name,
                assignee_id=assignee_id,
                priority=priority,
                visibility=visibility,
                origin=origin,
                origin_id=origin_id,
                boundary=boundary,
                thread_id=thread_id,
                session=owned_session,
            )
    await task_service.action_actor(session, ActionType.CREATE)
    reference = await quick_origin(
        origin=origin, origin_id=origin_id, boundary=boundary, thread_id=thread_id, session=session
    )
    if reference is not None:
        description = f"{description}\n\n{reference['href']}".strip()
    request = CreateTask(
        title=title,
        description=description,
        due_at=due_at,
        due_date=due_date if due_at is None else None,
        timezone=timezone_name,
        assignee_id=assignee_id,
        priority=priority,
        visibility=visibility,
    )
    return await task_service.create(request, session=session)


async def card(task_id, *, perms=None, boundary="cloud"):
    """Card projection: the task summary, its receipts and its authorized actions."""
    from app.services.task_run_admission import task_run_service
    from app.services.workspace.task_surface import canonical_task_actions

    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        row = await task_service._task(session, task_id, identity)
        (item,) = await task_service.project_for_actor([row], session, identity, authoritative=True)
        trigger = await session.scalar(
            select(TaskTrigger)
            .where(TaskTrigger.tenant_id == row.tenant_id, TaskTrigger.task_id == row.id)
            .execution_options(populate_existing=True)
        )
        participants = list(
            await session.execute(
                select(User.id, User.username, TaskParticipant.role)
                .join(TaskParticipant, TaskParticipant.user_id == User.id)
                .where(TaskParticipant.tenant_id == row.tenant_id, TaskParticipant.task_id == row.id)
                .order_by(TaskParticipant.role, User.id)
            )
        )
        scenarios = await _task_scenarios(session, identity, [item.id])
        sc_info = scenarios.get(item.id, {})
        summary = {
            **item.model_dump(),
            **_labels(item),
            "href": f"/web/tasks/{item.id}",
            "can_share": task_service._can_share(row, identity),
            "has_scenario": sc_info.get("has_scenario", False),
            "scenario_name": sc_info.get("scenario_name", ""),
            "run_revision": sc_info.get("run_revision"),
            "trigger": (
                {
                    "enabled": trigger.enabled,
                    "cron": trigger.cron_expression,
                    "timezone": trigger.timezone_name,
                    "next_due_at": trigger.next_due_at,
                    "revision": trigger.revision,
                }
                if trigger is not None
                else None
            ),
            "participants": [
                {"user_id": user_id, "username": username, "role": role} for user_id, username, role in participants
            ],
            **_deadline_fields(item),
        }
    actions = await canonical_task_actions(task_id, perms=perms, boundary=boundary)
    receipts = await task_run_service.list_receipts(task_id, limit=10)
    return {"task": summary, "actions": actions, "receipts": receipts["items"]}


async def set_schedule(task_id, *, revision, expected_version, enabled):
    """Arm or disarm the published schedule; never starts work by itself."""
    from app.services.task_run_triggers import task_trigger_service

    return await task_trigger_service.configure(
        task_id, revision=revision, expected_version=expected_version, enabled=enabled
    )


async def reschedule(task_id, *, expected_version, due_at=None, due_date=None, timezone_name="UTC"):
    from app.services.planner.contracts import TaskReschedule

    return await task_service.reschedule(
        task_id,
        TaskReschedule(
            expected_version=expected_version,
            scope="occurrence",
            due_at=due_at,
            due_date=due_date if due_at is None else None,
            timezone=timezone_name,
        ),
    )


async def quick_action(task_id: int, *, operation: str, expected_version: int | None = None) -> str:
    """Execute a quick command from the task card listbox menu."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from app.services.planner.canonical_tasks import UpdateTask
    from app.services.task_chat import task_chat_service

    task = await task_service.get(task_id)
    version = expected_version if (expected_version and expected_version > 0) else task.version

    if operation == "close":
        if task.status in OPEN_STATUSES:
            await task_service.complete(task_id, version)
        return "✓ Задача закрыта"

    if operation == "postpone":
        tz_name = task.timezone or "UTC"
        if task.due_at is not None:
            new_due_at = task.due_at + timedelta(days=1)
            new_due_date = None
        elif task.due_date is not None:
            new_due_at = None
            new_due_date = task.due_date + timedelta(days=1)
        else:
            new_due_at = None
            new_due_date = datetime.now(ZoneInfo(tz_name)).date() + timedelta(days=1)
        await reschedule(
            task_id,
            expected_version=version,
            due_at=new_due_at,
            due_date=new_due_date,
            timezone_name=tz_name,
        )
        return "✓ Срок задачи перенесён на день вперёд"

    if operation == "start":
        if not await task_chat_service.ai_chat_available():
            raise PermissionError("agent_unavailable")
        if task.status in OPEN_STATUSES and task.status != "in_progress":
            await task_service.update(
                task_id,
                UpdateTask(expected_version=version, scope="occurrence", status="in_progress"),
            )
        return "✓ Задача переведена в работу"

    if operation == "cancel":
        if task.status in OPEN_STATUSES:
            await task_service.update(
                task_id,
                UpdateTask(expected_version=version, scope="occurrence", status="cancelled"),
            )
        return "✓ Задача отменена"

    raise ValueError("invalid_quick_action")


__all__ = [
    "card",
    "can_manage_tasks",
    "create_task",
    "members",
    "pending_decisions",
    "quick_action",
    "reschedule",
    "set_schedule",
    "task_cards_by_ids",
    "task_list",
]
