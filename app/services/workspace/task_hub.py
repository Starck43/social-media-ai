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
TASK_SOURCES = ("all", "local", "services")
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


async def task_list(*, scope="mine", source="all", before_id=None, status="open", priority=None):
    """Actor-scoped page of canonical tasks plus their due/run annotations."""
    if (
        scope not in SCOPES
        or source not in TASK_SOURCES
        or status not in {"all", "open", *STATUS_LABELS}
        or (priority is not None and priority not in PRIORITY_LABELS)
    ):
        raise ValueError("invalid_task_query")
    if type(before_id) is not int and before_id is not None:
        raise ValueError("invalid_task_query")
    if before_id is not None and before_id <= 0:
        raise ValueError("invalid_task_query")
    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        query = select(Task).where(Task.tenant_id == identity[0], task_service.visibility(identity[1], identity[2]))
        query = task_service.filter_list(query, identity, "team" if scope == "team" else "mine")
        if status == "open":
            query = query.where(Task.status.in_(OPEN_STATUSES))
        elif status != "all":
            query = query.where(Task.status == status)
        if priority is not None:
            query = query.where(Task.priority == priority)
        if before_id is not None:
            query = query.where(Task.id < before_id)
        # «Из сервисов» reads the provider projection only; mixing two cursors in
        # one page would make «Показать более ранние» ambiguous.
        rows = (
            []
            if source == "services"
            else list(
                (
                    await session.scalars(
                        query.order_by(Task.id.desc()).limit(PAGE_SIZE + 1).execution_options(populate_existing=True)
                    )
                ).all()
            )
        )
        page_rows = rows[:PAGE_SIZE]
        items = await task_service.project_for_actor(page_rows, session, identity) if page_rows else []
        ids = [item.id for item in items]
        latest = await _latest_runs(session, ids)
        next_runs = await _next_runs(session, ids)
        delegable = await _delegable(session, [item.id for item in items if item.status in OPEN_STATUSES])
        editable = {row.id for row in page_rows if await task_service._can_edit(session, row, identity)}
        return {
            "items": [
                {
                    **item.model_dump(),
                    **_labels(item),
                    "href": f"/web/tasks/{item.id}",
                    "latest_run": latest.get(item.id),
                    "next_run_at": next_runs.get(item.id),
                    "delegable": item.id in delegable,
                    "editable": item.id in editable,
                }
                for item in items
            ],
            "scope": scope,
            "source": source,
            "status_filter": status,
            "priority_filter": priority or "",
            "next_before_id": rows[PAGE_SIZE - 1].id if len(rows) > PAGE_SIZE else None,
            "show_local": source != "services",
            "show_services": source != "local",
            "can_team": True,
            "can_manage": can_manage_tasks(),
        }


async def source_items(limit=20, cursor=None):
    """Upstream task rows for the «Источник» filter; read-only and fail-closed."""
    from app.services.task_sources import task_source_service

    sources = await task_source_service.connections()
    projection = {"state": "not_configured", "items": [], "next_cursor": None}
    selected = sources.get("selected_connection_id")
    if selected is not None:
        try:
            projection = await task_source_service.projection(connection_id=selected, cursor=cursor, limit=limit)
        except (PermissionError, LookupError, ValueError):
            projection = {"state": "source_unavailable", "items": [], "next_cursor": None}
    return sources, projection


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
        summary = {
            **item.model_dump(),
            **_labels(item),
            "href": f"/web/tasks/{item.id}",
            "can_share": task_service._can_share(row, identity),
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


__all__ = [
    "card",
    "can_manage_tasks",
    "create_task",
    "members",
    "pending_decisions",
    "reschedule",
    "set_schedule",
    "source_items",
    "task_list",
]
