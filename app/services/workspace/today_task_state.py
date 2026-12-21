"""Personal presentation state for canonical tasks; never changes a task or result."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


def canonical_key(key, workspace_id):
    if not isinstance(key, str) or not key.startswith("plan:task:"):
        return None
    parts = key.split(":")
    if len(parts) != 4 or parts[:3] != ["plan", "task", str(workspace_id)]:
        raise PermissionError("task_unavailable")
    if not parts[3].isascii() or not parts[3].isdecimal() or not 0 < int(parts[3]) < 2**63:
        raise ValueError("invalid_item_key")
    return int(parts[3])


def state_entry(row, *, now):
    until = row["snoozed_until"]
    if until is not None and until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    seen = row["seen_at"]
    state = "dismissed" if row["dismissed"] else "snoozed" if until and until > now else "seen" if seen else None
    if not state:
        return None
    return {
        "state": state,
        "until_iso": until.isoformat() if until else None,
        "seen_at": seen.isoformat() if seen else None,
    }


async def _actor(session, user_id, workspace_id):
    from app.services.planner.canonical_tasks import task_service
    from app.types import ActionType

    identity = await task_service.action_actor(session, ActionType.VIEW, member_channel="web")
    if identity[:2] != (workspace_id, user_id):
        raise PermissionError("task_unavailable")
    return identity


async def read_task_states(user_id, workspace_id):
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.models.planner import Task
    from app.models.planner.today_result_read import today_task_dispositions as t
    from app.services.planner.canonical_tasks import task_service

    async with async_session_maker() as session, session.begin():
        ident = await _actor(session, user_id, workspace_id)
        result = await session.execute(
            select(t)
            .join(Task, (Task.id == t.c.task_id) & (Task.tenant_id == t.c.tenant_id))
            .where(
                t.c.tenant_id == workspace_id,
                t.c.user_id == user_id,
                task_service.visibility(ident[1], ident[2]),
                Task.status.in_(("todo", "in_progress")),
            )
        )
        now = datetime.now(timezone.utc)
        return {
            f"plan:task:{workspace_id}:{r['task_id']}": entry
            for r in result.mappings()
            if (entry := state_entry(r, now=now)) is not None
        }


async def update_task_state(user_id, workspace_id, task_id, operation, *, minutes=240):
    from sqlalchemy import select
    from sqlalchemy.dialects.postgresql import insert

    from app.core.database import async_session_maker
    from app.models.planner.today_result_read import today_task_dispositions as t
    from app.services.planner.canonical_tasks import task_service

    now = datetime.now(timezone.utc)
    if operation == "snooze":
        values = {"snoozed_until": now + timedelta(minutes=max(5, min(minutes, 10080))), "dismissed": False}
    elif operation == "dismiss":
        values = {"snoozed_until": None, "dismissed": True}
    elif operation == "restore":
        values = {"snoozed_until": None, "dismissed": False}
    elif operation == "seen":
        values = {"seen_at": now}
    else:
        raise ValueError("invalid_operation")
    async with async_session_maker() as session, session.begin():
        identity = await _actor(session, user_id, workspace_id)
        task = await task_service._task(session, task_id, identity)
        if task.status not in {"todo", "in_progress"}:
            raise PermissionError("task_unavailable")
        stmt = insert(t).values(tenant_id=workspace_id, user_id=user_id, task_id=task_id, **values)
        await session.execute(
            stmt.on_conflict_do_update(index_elements=[t.c.tenant_id, t.c.user_id, t.c.task_id], set_=values)
        )
        row = (
            (
                await session.execute(
                    select(t).where(t.c.tenant_id == workspace_id, t.c.user_id == user_id, t.c.task_id == task_id)
                )
            )
            .mappings()
            .one()
        )
        return state_entry(row, now=now)
