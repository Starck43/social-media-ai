"""Task notes. Filter the current audience before reading either note body."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import and_, func, literal_column, or_, select, tuple_

from app.core.database import async_session_maker
from app.models.identity.user import User
from app.models.planner.canonical_task import task_note_attachments, task_notes
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.services.workspace.task_hub import authorized_card_row
from app.services.workspace.task_note_attachments import (
    NoteAttachmentError,
    delete_blob,
    delete_note_blobs,
    prepare_note_files,
    read_blob,
    save_blob,
)
from app.types import ActionType

PAGE_SIZE = 40


def _scope(columns, task):
    return and_(columns.tenant_id == task.tenant_id, columns.task_id == task.id)


def _visible(columns, task, actor_id):
    return and_(
        _scope(columns, task),
        or_(and_(~columns.team, columns.author_id == actor_id), and_(columns.team, task.visibility != "private")),
    )


def _body(value, *, allow_empty: bool = False):
    if value is None and allow_empty:
        return ""
    if not isinstance(value, str) or len(value) > 4000 or "\x00" in value:
        raise ValueError("invalid_note")
    cleaned = value.strip()
    if not cleaned and not allow_empty:
        raise ValueError("invalid_note")
    return cleaned


async def note_history(task_id: int, *, focus: UUID | None = None, before: UUID | None = None):
    async with async_session_maker() as session, session.begin():
        identity, task = await authorized_card_row(session, task_id, member_channel="web")
        return await _history(session, task, identity, focus=focus, before=before)


async def append_note(
    task_id: int,
    body: str | None,
    *,
    team: bool,
    reply_to: UUID | None = None,
    files: list[tuple[str | None, str | None, bytes]] | None = None,
):
    prepared_files = prepare_note_files(files or [])
    body = _body(body, allow_empty=bool(prepared_files))
    note_id = uuid4()
    saved_ids: list[tuple[int, UUID]] = []
    try:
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
            await session.execute(
                task_notes.insert().values(
                    id=note_id,
                    tenant_id=task.tenant_id,
                    task_id=task.id,
                    author_id=identity[1],
                    team=team,
                    body_encrypted=body,
                    reply_to_id=reply_to,
                )
            )
            for item in prepared_files:
                att_id = uuid4()
                save_blob(task.tenant_id, note_id, att_id, item.data)
                saved_ids.append((task.tenant_id, att_id))
                await session.execute(
                    task_note_attachments.insert().values(
                        id=att_id,
                        tenant_id=task.tenant_id,
                        task_id=task.id,
                        note_id=note_id,
                        filename_encrypted=item.filename,
                        content_type=item.content_type,
                        size_bytes=item.size_bytes,
                        sha256=item.sha256,
                    )
                )
            return await _history(session, task, identity, focus=note_id)
    except Exception:
        for tenant_id, att_id in saved_ids:
            delete_blob(tenant_id, note_id, att_id)
        raise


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


async def edit_note(
    task_id: int,
    note_id: UUID,
    body: str | None,
    *,
    expected_updated_at: datetime | None,
    remove_attachment_ids: list[UUID] | None = None,
    files: list[tuple[str | None, str | None, bytes]] | None = None,
):
    c = task_notes.c
    a = task_note_attachments.c
    remove_set = set(remove_attachment_ids or ())
    saved_ids: list[tuple[int, UUID]] = []
    removed_ids: list[tuple[int, UUID]] = []
    try:
        async with async_session_maker() as session, session.begin():
            identity, task, updated_at, owned = await _locked_owned_note(session, task_id, note_id)
            if updated_at != expected_updated_at:
                raise PlannerConflict("note_changed")
            existing_rows = (
                await session.execute(
                    select(a.id, a.size_bytes).where(
                        a.tenant_id == task.tenant_id, a.task_id == task.id, a.note_id == note_id
                    )
                )
            ).all()
            kept_rows = [row for row in existing_rows if row.id not in remove_set]
            to_delete = [row.id for row in existing_rows if row.id in remove_set]
            prepared_files = prepare_note_files(
                files or [],
                existing_count=len(kept_rows),
                existing_total_bytes=sum(int(row.size_bytes) for row in kept_rows),
            )
            cleaned_body = _body(body, allow_empty=bool(kept_rows or prepared_files))
            if to_delete:
                await session.execute(
                    task_note_attachments.delete().where(
                        a.tenant_id == task.tenant_id,
                        a.task_id == task.id,
                        a.note_id == note_id,
                        a.id.in_(to_delete),
                    )
                )
                removed_ids = [(task.tenant_id, att_id) for att_id in to_delete]
            for item in prepared_files:
                att_id = uuid4()
                save_blob(task.tenant_id, note_id, att_id, item.data)
                saved_ids.append((task.tenant_id, att_id))
                await session.execute(
                    task_note_attachments.insert().values(
                        id=att_id,
                        tenant_id=task.tenant_id,
                        task_id=task.id,
                        note_id=note_id,
                        filename_encrypted=item.filename,
                        content_type=item.content_type,
                        size_bytes=item.size_bytes,
                        sha256=item.sha256,
                    )
                )
            stamp = func.greatest(
                func.clock_timestamp(),
                func.coalesce(c.updated_at, c.created_at) + literal_column("INTERVAL '1 microsecond'"),
            )
            await session.execute(
                task_notes.update().where(owned).values(body_encrypted=cleaned_body, updated_at=stamp)
            )
            page = await _history(session, task, identity, focus=note_id)
    except Exception:
        for tenant_id, att_id in saved_ids:
            delete_blob(tenant_id, note_id, att_id)
        raise
    for tenant_id, att_id in removed_ids:
        delete_blob(tenant_id, note_id, att_id)
    return page


async def delete_note(task_id: int, note_id: UUID):
    async with async_session_maker() as session, session.begin():
        identity, task, _, owned = await _locked_owned_note(session, task_id, note_id)
        tenant_id = task.tenant_id
        await session.execute(task_notes.delete().where(owned))
        page = await _history(session, task, identity)
    delete_note_blobs(tenant_id, note_id)
    return page


async def get_note_attachment(task_id: int, note_id: UUID, attachment_id: UUID) -> tuple[str, str, bytes]:
    c = task_notes.c
    a = task_note_attachments.c
    async with async_session_maker() as session, session.begin():
        identity, task = await authorized_card_row(session, task_id, member_channel="web")
        row = (
            await session.execute(
                select(a.filename_encrypted, a.content_type, a.size_bytes, a.sha256)
                .join(task_notes, and_(c.id == a.note_id, c.tenant_id == a.tenant_id, c.task_id == a.task_id))
                .where(_visible(c, task, identity[1]), a.note_id == note_id, a.id == attachment_id)
            )
        ).one_or_none()
        if row is None:
            raise PlannerUnavailable("note_attachment_unavailable")
        tenant_id = task.tenant_id
        filename = row.filename_encrypted
        content_type = row.content_type
        size_bytes = int(row.size_bytes)
        sha256 = row.sha256
    data = read_blob(tenant_id, note_id, attachment_id, expected_sha256=sha256, expected_size=size_bytes)
    return filename, content_type, data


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
    a = task_note_attachments.c
    parent_note = task_notes.alias("visible_note_parent")
    parent = parent_note.c
    visible = _visible(c, task, actor_id)
    query = (
        select(
            task_notes,
            User.username.label("author_username"),
            parent.id.label("parent_id"),
            parent.body_encrypted.label("parent_body"),
        )
        .outerjoin(User, User.id == c.author_id)
        .outerjoin(
            parent_note,
            and_(_visible(parent, task, actor_id), parent.id == c.reply_to_id, parent.team == c.team),
        )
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
    page_rows = rows[:PAGE_SIZE]
    attachments_by_note: dict[UUID, list[dict]] = {}
    if page_rows:
        note_ids = [row.id for row in page_rows]
        att_rows = (
            await session.execute(
                select(a.id, a.note_id, a.filename_encrypted, a.content_type, a.size_bytes)
                .where(a.tenant_id == task.tenant_id, a.task_id == task.id, a.note_id.in_(note_ids))
                .order_by(a.created_at.asc(), a.id.asc())
            )
        ).all()
        for att in att_rows:
            attachments_by_note.setdefault(att.note_id, []).append(
                {
                    "id": str(att.id),
                    "filename": att.filename_encrypted,
                    "content_type": att.content_type,
                    "size_bytes": int(att.size_bytes),
                    "url": f"/web/tasks/{task.id}/notes/{att.note_id}/attachments/{att.id}",
                }
            )
    can_team_edit = (
        any(row.team for row in rows)
        and task_service.action_allowed(identity, ActionType.UPDATE)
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
                "attachments": attachments_by_note.get(row.id, []),
                "created_at": row.created_at,
                "edited": row.updated_at is not None,
                "edit_version": row.updated_at.isoformat() if row.author_id == actor_id and row.updated_at else "",
                "reply": (
                    {
                        "id": str(row.parent_id),
                        "excerpt": " ".join(row.parent_body.split())[:120] or "Вложение",
                    }
                    if row.parent_id is not None
                    else None
                ),
            }
            for row in reversed(page_rows)
        ],
        "older": str(rows[PAGE_SIZE - 1].id) if len(rows) > PAGE_SIZE else None,
        "focus": str(focus) if focus else None,
    }
