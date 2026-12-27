"""Task notes. Filter the current audience before reading either note body."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import and_, func, literal_column, or_, select, tuple_

from app.core.database import async_session_maker
from app.models.identity.user import User
from app.models.planner.canonical_task import task_notes
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.services.workspace.task_hub import authorized_card_row
from app.types import ActionType

PAGE_SIZE = 40


def _scope(columns, task):
    return and_(columns.tenant_id == task.tenant_id, columns.task_id == task.id)


def _visible(columns, task, actor_id):
    return and_(
        _scope(columns, task),
        or_(and_(~columns.team, columns.author_id == actor_id), and_(columns.team, task.visibility != "private")),
    )


def _body(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4000 or "\x00" in value:
        raise ValueError("invalid_note")
    return value.strip()


async def note_history(task_id: int, *, focus: UUID | None = None, before: UUID | None = None):
    async with async_session_maker() as session, session.begin():
        identity, task = await authorized_card_row(session, task_id, member_channel="web")
        return await _history(session, task, identity, focus=focus, before=before)


async def append_note(task_id: int, body: str, *, team: bool, reply_to: UUID | None = None):
    body = _body(body)
    async with async_session_maker() as session, session.begin():
        identity, task = await authorized_card_row(session, task_id, member_channel="web", edit=team)
        if team and task.visibility == "private":
            raise PermissionError("task_note_denied")
        if reply_to is not None:
            c = task_notes.c
            # Serialize reply against parent deletion, and never read its text
            # for admission. The FK independently clears committed children.
            parent = await session.scalar(
                select(c.id)
                .where(_visible(c, task, identity[1]), c.id == reply_to, c.team == team)
                .with_for_update()
            )
            if parent is None:
                raise PlannerUnavailable("note_unavailable")
            identity, task = await authorized_card_row(session, task_id, member_channel="web", edit=team)
            if team and task.visibility == "private":
                raise PermissionError("task_note_denied")
        note_id = uuid4()
        await session.execute(
            task_notes.insert().values(
                id=note_id, tenant_id=task.tenant_id, task_id=task.id, author_id=identity[1], team=team,
                body_encrypted=body, reply_to_id=reply_to,
            )
        )
        return await _history(session, task, identity, focus=note_id)


async def _locked_owned_note(session, task_id, note_id):
    c = task_notes.c
    identity, task = await authorized_card_row(session, task_id, member_channel="web")
    owned = and_(_visible(c, task, identity[1]), c.id == note_id, c.author_id == identity[1])
    team = await session.scalar(select(c.team).where(owned))
    if team is None:
        raise PlannerUnavailable("note_unavailable")
    # Use task -> note lock order for team writes, consistent with task deletion.
    if team:
        identity, task = await authorized_card_row(session, task_id, member_channel="web", edit=True)
        if task.visibility == "private":
            raise PlannerUnavailable("note_unavailable")
    predicate = and_(_visible(c, task, identity[1]), c.id == note_id, c.author_id == identity[1], c.team == team)
    record = (await session.execute(select(c.updated_at).where(predicate).with_for_update())).one_or_none()
    if record is None:
        raise PlannerUnavailable("note_unavailable")
    # A lock wait must not turn old membership rights into a new mutation.
    identity, task = await authorized_card_row(session, task_id, member_channel="web", edit=team)
    if team and task.visibility == "private":
        raise PlannerUnavailable("note_unavailable")
    return identity, task, record[0], predicate


async def edit_note(task_id: int, note_id: UUID, body: str, *, expected_updated_at: datetime | None):
    body = _body(body)
    c = task_notes.c
    async with async_session_maker() as session, session.begin():
        identity, task, updated_at, owned = await _locked_owned_note(session, task_id, note_id)
        if updated_at != expected_updated_at:
            raise PlannerConflict("note_changed")
        stamp = func.greatest(
            func.clock_timestamp(),
            func.coalesce(c.updated_at, c.created_at) + literal_column("INTERVAL '1 microsecond'"),
        )
        await session.execute(task_notes.update().where(owned).values(body_encrypted=body, updated_at=stamp))
        return await _history(session, task, identity, focus=note_id)


async def delete_note(task_id: int, note_id: UUID):
    async with async_session_maker() as session, session.begin():
        identity, task, _, owned = await _locked_owned_note(session, task_id, note_id)
        await session.execute(task_notes.delete().where(owned))
        return await _history(session, task, identity)


async def has_visible_notes(session, task, actor_id) -> bool:
    c = task_notes.c
    visible = and_(
        c.tenant_id == task.tenant_id,
        c.task_id == task.id,
        or_(and_(~c.team, c.author_id == actor_id), and_(c.team, task.visibility != "private")),
    )
    return (await session.execute(select(c.id).where(visible).limit(1))).first() is not None


async def _history(session, task, identity, *, focus=None, before=None):
    actor_id = identity[1]
    c = task_notes.c
    parent_note = task_notes.alias("visible_note_parent")
    parent = parent_note.c
    visible = _visible(c, task, actor_id)
    query = (
        select(task_notes, User.username.label("author_username"), parent.id.label("parent_id"),
               parent.body_encrypted.label("parent_body"))
        .outerjoin(User, User.id == c.author_id)
        .outerjoin(parent_note, and_(_visible(parent, task, actor_id), parent.id == c.reply_to_id,
                                         parent.team == c.team))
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
    can_team_edit = (
        any(row.team for row in rows) and task_service.action_allowed(identity, ActionType.UPDATE)
        and await task_service._can_edit(session, task, identity)
    )
    return {
        "items": [
            {
                "id": str(row.id),
                "own": row.author_id == actor_id,
                "can_reply": not row.team or can_team_edit,
                "can_change": row.author_id == actor_id and (not row.team or can_team_edit),
                "author_username": row.author_username or f"Пользователь #{row.author_id}",
                "team": row.team,
                "body": row.body_encrypted,
                "created_at": row.created_at,
                "edited": row.updated_at is not None,
                "edit_version": row.updated_at.isoformat() if row.author_id == actor_id and row.updated_at else "",
                "reply": {"id": str(row.parent_id), "excerpt": " ".join(row.parent_body.split())[:120]}
                if row.parent_id is not None else None,
            }
            for row in reversed(rows[:PAGE_SIZE])
        ],
        "older": str(rows[PAGE_SIZE - 1].id) if len(rows) > PAGE_SIZE else None,
        "focus": str(focus) if focus else None,
    }
