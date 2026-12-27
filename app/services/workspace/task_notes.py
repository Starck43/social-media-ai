"""Append-only card notes. Filter by the current audience before reading ciphertext."""

from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select, tuple_

from app.core.database import async_session_maker
from app.models.identity.user import User
from app.models.planner.canonical_task import task_notes
from app.services.planner.tasks import PlannerUnavailable
from app.services.workspace.task_hub import authorized_card_row

PAGE_SIZE = 40


async def note_history(task_id: int, *, focus: UUID | None = None, before: UUID | None = None):
    async with async_session_maker() as session, session.begin():
        identity, task = await authorized_card_row(session, task_id, member_channel="web")
        return await _history(session, task, identity[1], focus=focus, before=before)


async def append_note(task_id: int, body: str, *, team: bool):
    async with async_session_maker() as session, session.begin():
        identity, task = await authorized_card_row(session, task_id, member_channel="web", edit=team)
        if team and task.visibility == "private":
            raise PermissionError("task_note_denied")
        if not isinstance(body, str) or not body.strip() or len(body) > 4000 or "\x00" in body:
            raise ValueError("invalid_note")
        note_id = uuid4()
        await session.execute(
            task_notes.insert().values(
                id=note_id,
                tenant_id=task.tenant_id,
                task_id=task.id,
                author_id=identity[1],
                team=team,
                body_encrypted=body.strip(),
            )
        )
        return await _history(session, task, identity[1], focus=note_id)


async def has_visible_notes(session, task, actor_id) -> bool:
    c = task_notes.c
    visible = and_(
        c.tenant_id == task.tenant_id,
        c.task_id == task.id,
        or_(and_(~c.team, c.author_id == actor_id), and_(c.team, task.visibility != "private")),
    )
    return (await session.execute(select(c.id).where(visible).limit(1))).first() is not None


async def _history(session, task, actor_id, *, focus=None, before=None):
    c = task_notes.c
    visible = and_(
        c.tenant_id == task.tenant_id,
        c.task_id == task.id,
        or_(and_(~c.team, c.author_id == actor_id), and_(c.team, task.visibility != "private")),
    )
    query = (
        select(task_notes, User.username.label("author_username"))
        .outerjoin(User, User.id == c.author_id)
        .where(visible)
    )
    anchor = focus or before
    if anchor:
        key = (await session.execute(select(c.created_at, c.id).where(visible, c.id == anchor))).one_or_none()
        if key is None:
            raise PlannerUnavailable("note_unavailable")
        pos = tuple_(c.created_at, c.id)
        query = query.where(pos <= tuple(key) if focus else pos < tuple(key))
    rows = (await session.execute(query.order_by(c.created_at.desc(), c.id.desc()).limit(PAGE_SIZE + 1))).all()
    return {
        "items": [
            {
                "id": str(row.id),
                "own": row.author_id == actor_id,
                "author_username": row.author_username or f"Пользователь #{row.author_id}",
                "team": row.team,
                "body": row.body_encrypted,
                "created_at": row.created_at,
            }
            for row in reversed(rows[:PAGE_SIZE])
        ],
        "older": str(rows[PAGE_SIZE - 1].id) if len(rows) > PAGE_SIZE else None,
        "focus": str(focus) if focus else None,
    }
