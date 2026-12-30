from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional, Sequence

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import with_db_session

from .base_manager import BaseManager

if TYPE_CHECKING:
    from ..agent.agent_message import AgentMessage
    from ..agent.agent_session import AgentSession


def _is_session_chat_conflict(error: IntegrityError) -> bool:
    """Recognize only the named PostgreSQL uniqueness conflict, never its text."""
    original = error.orig
    code = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    if code != "23505":
        return False
    constraint = getattr(original, "constraint_name", None)
    if constraint is None:
        constraint = getattr(getattr(original, "diag", None), "constraint_name", None)
    if constraint is None:
        # SQLAlchemy's asyncpg adapter keeps driver diagnostics on the cause.
        constraint = getattr(getattr(original, "__cause__", None), "constraint_name", None)
    return constraint == "uq_agent_session_tenant_channel_chat"


def _confirmation_snapshot(value: Any) -> str | None:
    """Compare JSON intent snapshots without Python's bool/integer equality."""
    if not isinstance(value, dict):
        return None
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return None


class AgentSessionManager(BaseManager["AgentSession"]):
    """Sessions of the agent: one row per (tenant, channel, chat_id)."""

    def __init__(self):
        from ..agent.agent_session import AgentSession

        super().__init__(AgentSession)

    async def get_or_create(
        self,
        *,
        channel: str,
        chat_id: str,
        kind: str = "private",
        is_owner: bool = False,
    ) -> AgentSession | None:
        """Fetch the conversation for this chat, creating it on first contact.

        Scoped to the current tenant: the same chat in another workspace is a
        different conversation and is neither visible nor adopted here.

        `is_owner` is upgraded (never downgraded) so adding an id to the
        allowlist later does not require touching existing rows.
        """
        session = await self.get(channel=channel, chat_id=chat_id)
        if session is None:
            try:
                return await self.create(
                    channel=channel,
                    chat_id=chat_id,
                    kind=kind,
                    is_owner=is_owner,
                    is_active=True,
                    state={},
                )
            except IntegrityError as error:
                # create() owns its transaction and has already rolled it back.
                # Recover only a committed winner visible in the current tenant
                # (now always the concurrent same-tenant creator).
                if not _is_session_chat_conflict(error):
                    raise
                session = await self.get(channel=channel, chat_id=chat_id)
                if session is None:
                    # Deleted winners are not adopted; no bypass or retry.
                    raise
        if is_owner and not session.is_owner:
            return await self.update_by_id(session.id, is_owner=True)
        return session

    async def touch(self, session_id: int, when: Optional[datetime] = None) -> None:
        """Record activity timestamp (used for idle detection / retention)."""
        await self.update_by_id(session_id, last_message_at=when or datetime.now(timezone.utc))

    @with_db_session
    async def patch_state(
        self,
        session_id: int,
        updates: dict[str, Any],
        session: AsyncSession,
    ) -> dict[str, Any] | None:
        """Merge keys from fresh locked state; None deletes, other keys survive.

        This merges keys only; exact-intent consumption uses the dedicated
        consume_pending_confirmation method. Full-state replacements are not
        fenced. Caller-owned transactions retain the row lock until their own
        commit/rollback, following with_db_session semantics.
        """
        criteria = (self.model.id == session_id, *self._tenant_criterion())
        statement = select(self.model.state).where(*criteria).with_for_update()
        row = (await session.execute(statement)).first()
        if row is None:
            return None
        state = dict(row[0]) if isinstance(row[0], dict) else {}
        for key, value in updates.items():
            if value is None:
                state.pop(key, None)
            else:
                state[key] = value
        await session.execute(
            update(self.model).where(*criteria).values(state=state).execution_options(synchronize_session=False)
        )
        return state

    async def set_state(self, session_id: int, **updates: Any) -> None:
        """Merge keys into state atomically (pass value=None to drop a key)."""
        await self.patch_state(session_id, updates)

    async def append_web_request(
        self, session_id: int, content: str | None, actor: dict[str, Any]
    ) -> tuple[AgentMessage, dict[str, Any]]:
        """Append a model request and supersede this actor's review in one transaction.

        Lock the session before inserting the message (and taking its FK lock).
        Publication and one-use consumption acquire the same row lock first.
        """
        from .agent_message_manager import agent_messages

        async with self._get_owned_session() as db:
            row = await db.scalar(
                select(self.model)
                .where(
                    self.model.id == session_id,
                    *self._tenant_criterion(),
                    self.model.channel == "web",
                    self.model.is_active.is_(True),
                )
                .with_for_update()
            )
            if row is None or row.tenant_id != actor.get("tenant_id"):
                raise PermissionError("web_session_unavailable")
            state = dict(row.state or {})
            pending = state.get("pending_confirmation")
            if isinstance(pending, dict) and pending.get("name") in {"task_plan_drafts", "task_launch_confirm"}:
                auth = pending.get("authorization")
                if isinstance(auth, dict) and _confirmation_snapshot(auth.get("actor")) == _confirmation_snapshot(
                    actor
                ):
                    state.pop("pending_confirmation")
                    row.state = state
            message = await agent_messages.create(session=db, session_id=session_id, role="user", content=content)
            row.last_message_at = datetime.now(timezone.utc)
        return message, state

    async def stage_draft_confirmation(
        self, session_id: int, request_id: int | None, intent: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Publish a draft review only for the latest persisted user turn.

        The session row serializes this check with consumption and replacement.
        Check the transcript too: a newer turn may have cancelled or consumed
        its review already, leaving no pending snapshot to compare against.
        """
        from ..agent.agent_message import AgentMessage

        if type(request_id) is not int or request_id < 1:
            return None
        async with self._get_owned_session() as db:
            row = await db.scalar(
                select(self.model)
                .where(self.model.id == session_id, *self._tenant_criterion(), self.model.is_active.is_(True))
                .with_for_update()
            )
            if row is None:
                return None
            latest = await db.scalar(
                select(AgentMessage.id)
                .where(
                    AgentMessage.tenant_id == row.tenant_id,
                    AgentMessage.session_id == session_id,
                    AgentMessage.role == "user",
                )
                .order_by(AgentMessage.id.desc())
                .limit(1)
            )
            if latest != request_id:
                return None
            state = dict(row.state or {})
            existing = state.get("pending_confirmation")
            if existing and (
                existing.get("name") not in {"task_plan_drafts", "task_launch_confirm"}
                or existing.get("authorization") != intent["authorization"]
            ):
                return None
            state["pending_confirmation"] = intent
            row.state = state
        return state

    async def revise_draft_confirmation(
        self, db: AsyncSession, session_id: int, chat_id: str, expected: dict, replacement: dict, review: str
    ) -> bool:
        """Caller holds the planner's account, permission and root locks through commit."""
        from .agent_message_manager import agent_messages

        snapshot = _confirmation_snapshot(expected)
        if (
            snapshot is None
            or expected.get("name") != "task_plan_drafts"
            or replacement.get("name") != expected["name"]
        ):
            return False
        row = await db.scalar(
            select(self.model)
            .where(
                self.model.id == session_id,
                *self._tenant_criterion(),
                self.model.channel == "web",
                self.model.chat_id == chat_id,
                self.model.is_active.is_(True),
            )
            .with_for_update()
        )
        if row is None or _confirmation_snapshot((row.state or {}).get("pending_confirmation")) != snapshot:
            return False
        # The old review can expire while waiting for ANY of the locks, including this last one.
        if datetime.fromisoformat(expected["expires_at"]) <= datetime.now(timezone.utc):
            return False
        row.state = {**row.state, "pending_confirmation": replacement}
        # A new user turn also fences late tool replies from the previous turn.
        for role, content in (("user", "Отредактировано предложение связанных задач."), ("assistant", review)):
            await agent_messages.create(session=db, session_id=session_id, role=role, content=content)
        row.last_message_at = datetime.now(timezone.utc)
        return True

    async def consume_pending_confirmation(
        self,
        session_id: int,
        expected: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Remove only the observed intent, returning state AFTER owned commit.

        No caller-owned transaction is accepted: a provisional removal must not
        authorize a handler before commit. A commit error/uncertain acknowledgement
        propagates without granting dispatch. This does not fence the external
        effect itself or prevent privileged full-state replacement.
        """
        snapshot = _confirmation_snapshot(expected)
        if snapshot is None:
            return None
        criteria = (
            self.model.id == session_id,
            *self._tenant_criterion(),
            self.model.is_active.is_(True),
        )
        async with self._get_owned_session() as session:
            statement = select(self.model.state).where(*criteria).with_for_update()
            row = (await session.execute(statement)).first()
            if row is None or not isinstance(row[0], dict):
                return None
            state = dict(row[0])
            if _confirmation_snapshot(state.get("pending_confirmation")) != snapshot:
                return None
            state.pop("pending_confirmation")
            await session.execute(
                update(self.model).where(*criteria).values(state=state).execution_options(synchronize_session=False)
            )
        return state

    async def set_update_offset(self, session_id: int, offset: int) -> None:
        await self.set_state(session_id, update_offset=offset)

    async def active_sessions(self, channel: Optional[str] = None) -> Sequence["AgentSession"]:
        """Enabled conversations, optionally narrowed to one channel."""
        if channel:
            return await self.filter(channel=channel, is_active=True)
        return await self.filter(is_active=True)


agent_sessions = AgentSessionManager()
