from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional

from sqlalchemy import case, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import with_db_session

from .base_manager import BaseManager

if TYPE_CHECKING:
    from ..agent.agent_message import AgentMessage


class AgentMessageManager(BaseManager["AgentMessage"]):
    """Conversation history for the agent loop."""

    def __init__(self):
        from ..agent.agent_message import AgentMessage

        super().__init__(AgentMessage)

    async def append(
        self,
        *,
        session_id: int,
        role: str,
        content: Optional[str] = None,
        tool_calls: Optional[list[dict[str, Any]]] = None,
        tool_name: Optional[str] = None,
        tokens: Optional[int] = None,
        cost: Optional[float] = None,
    ) -> "AgentMessage":
        """Persist one conversation turn."""
        return await self.create(
            session_id=session_id,
            role=role,
            content=content,
            tool_calls=tool_calls,
            tool_name=tool_name,
            tokens=tokens,
            cost=cost,
        )

    async def recent(self, session_id: int, limit: int = 20) -> list["AgentMessage"]:
        """Last `limit` turns, oldest first (ready to feed into an LLM)."""
        model = self.model
        assert model is not None
        rows = await self.filter(session_id=session_id).order_by(model.id.desc()).limit(limit)
        return list(reversed(list(rows)))

    @with_db_session
    async def context_snapshot(
        self,
        session_id: int,
        limit: int,
        through_id: int | None,
        *,
        resume_from: int | None = None,
        session: AsyncSession,
    ):
        """One MVCC snapshot for the checkpoint, excerpts and disjoint full-turn suffix."""
        m = self.model
        scope = [m.session_id == session_id, *self._tenant_criterion()]
        if through_id is not None:
            scope.append(m.id <= through_id)
        # Confirmation replies are user rows, but their tool result belongs to
        # the active request. Align the soft boundary before that result.
        boundary = [*scope, m.id <= resume_from] if resume_from is not None else scope
        recent = select(m.id, m.role).where(*boundary).order_by(m.id.desc()).limit(max(limit, 1)).subquery()
        # A long active tool round may extend beyond the soft row window.
        start = select(
            func.coalesce(
                select(func.min(recent.c.id)).where(recent.c.role == "user").scalar_subquery(),
                select(func.max(m.id)).where(*boundary, m.role == "user").scalar_subquery(),
                0,
            ).label("id")
        ).cte("turn_start")
        from app.agent.context import TASK_TOPIC_PREFIX

        # The task envelope is server-supplied and may dwarf the actual request.
        delimiter = func.strpos(m.content, "]\n")
        offset = case((m.content.startswith(TASK_TOPIC_PREFIX) & (delimiter > 0), delimiter + 2), else_=1)
        older = (
            select(m.id, m.role, func.substr(m.content, offset, 160).label("content"), literal(True).label("excerpt"))
            .where(*scope, m.id < start.c.id, m.role.in_(("user", "assistant")), m.content != "")
            .order_by(m.id.desc())
            .limit(8)
        ).subquery()
        suffix = select(m.id, m.role, m.content, m.tool_calls, m.tool_name).where(*scope, m.id >= start.c.id)
        statement = (
            suffix.add_columns(literal(False).label("excerpt"))
            .union_all(select(older.c.id, older.c.role, older.c.content, literal(None), literal(None), older.c.excerpt))
            .order_by("id")
        )
        rows = (await session.execute(statement)).all()
        return [r for r in rows if r.excerpt], [r for r in rows if not r.excerpt]

    async def clear(self, session_id: int) -> int:
        """Drop the transcript of a conversation (keeps the session row)."""
        return await self.filter(session_id=session_id).delete()

    async def cost_today(self, now: Optional[datetime] = None) -> float:
        """Total USD spent by the agent today (UTC day) — the daily cap check."""
        from datetime import timezone

        now = now or datetime.now(timezone.utc)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        rows = await self.filter(created_at__gte=day_start)
        return sum(float(row.cost or 0.0) for row in rows)

    async def record_usage(self, *, session_id: int, usage: dict[str, Any]) -> None:
        """Attribute token/cost metadata from an LLM reply to the latest turn.

        An unresolved cost keeps the column NULL instead of a numeric zero: the
        turn then counts as unknown spend, not as a free call.
        """
        from app.services.ai.output_contracts import known_cost_usd

        tokens = int(usage.get("total_tokens") or 0)
        cost = known_cost_usd({"usage": usage})
        if not tokens and cost is None:
            return
        model = self.model
        assert model is not None
        latest = await self.filter(session_id=session_id).order_by(model.id.desc()).limit(1)
        latest = list(latest)
        if not latest:
            return
        row = latest[0]
        await self.update_by_id(row.id, tokens=tokens, cost=cost)


agent_messages = AgentMessageManager()
