from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar

from sqlalchemy import JSON, Boolean, Column, DateTime, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped

from ...core.config import settings
from ...core.decorators import app_label
from ..base import Base, TenantScopedMixin, TimestampMixin

if TYPE_CHECKING:
    from ..managers.agent_session_manager import AgentSessionManager


@app_label("agent")
class AgentSession(Base, TenantScopedMixin, TimestampMixin):
    """One conversation with the agent (a private chat or a channel feed).

    Ownership is per workspace: the same chat in two tenants is two
    conversations, never a shared transcript (enforced by
    `uq_agent_session_tenant_channel_chat`).

    `state` holds volatile per-chat bookkeeping — most importantly the Telegram
    `update_offset`, so a restart does not replay old messages.
    """

    __tablename__ = "agent_sessions"
    __table_args__ = (
        # Scoped by tenant: the same messenger/web identity may talk to the
        # agent in several workspaces, and each conversation stays private to
        # the workspace that owns it (see `uq_agent_memory_tenant_scope_key`).
        UniqueConstraint("tenant_id", "channel", "chat_id", name="uq_agent_session_tenant_channel_chat"),
        # Tenant-checked target for dependants that must not cross workspaces
        # (the task conversation binding). Trivially unique; an index only.
        UniqueConstraint("tenant_id", "id", name="uq_agent_session_tenant_id"),
        Index("ix_agent_sessions_tenant_id", "tenant_id"),
        {"schema": settings.DB_SCHEMA},
    )

    id: Mapped[int] = Column(Integer, primary_key=True)
    channel: Mapped[str] = Column(String(20), nullable=False)  # 'telegram' | 'max'
    chat_id: Mapped[str] = Column(String(100), nullable=False)
    kind: Mapped[str] = Column(String(20), default="private", nullable=False, server_default="private")
    is_owner: Mapped[bool] = Column(Boolean, default=False, nullable=False, server_default="false")
    is_active: Mapped[bool] = Column(Boolean, default=True, nullable=False, server_default="true")
    state: Mapped[dict[str, Any] | None] = Column(
        # JSON, not JSONB: cheaper writes, and we never query inside it.
        JSON,
        nullable=True,
    )
    last_message_at: Mapped[datetime | None] = Column(DateTime(timezone=True), nullable=True)

    if TYPE_CHECKING:
        from ..managers.base_manager import BaseManager

        objects: ClassVar[AgentSessionManager | BaseManager]
    else:
        objects: ClassVar = None

    def __str__(self) -> str:
        return f"AgentSession#{self.id}[{self.channel}:{self.chat_id}]"

    @property
    def update_offset(self) -> int | None:
        """Telegram long-polling offset stored in `state`."""
        return (self.state or {}).get("update_offset")

    @property
    def pending_confirmation(self) -> dict[str, Any] | None:
        """Write-tool call awaiting the owner's confirmation (see agent/runtime)."""
        value = (self.state or {}).get("pending_confirmation")
        return value if isinstance(value, dict) else None

    async def save_state(self, state: dict[str, Any]) -> None:
        """Persist the volatile per-chat state dict."""
        from ..managers.agent_session_manager import agent_sessions

        await agent_sessions.update_by_id(self.id, state=state)
        self.state = state

    async def append_message(
        self,
        role: str,
        content: str | None = None,
        *,
        tool_calls: list[dict[str, Any]] | None = None,
        tool_call_id: str | None = None,
    ) -> Any:
        """Persist one conversation turn and bump the activity timestamp."""
        from ..managers.agent_message_manager import agent_messages
        from ..managers.agent_session_manager import agent_sessions

        row = await agent_messages.append(
            session_id=self.id,
            role=role,
            content=content,
            tool_calls=tool_calls,
            tool_name=tool_call_id,
        )
        await agent_sessions.touch(self.id)
        return row

    async def append(
        self,
        role: str,
        content: str | None = None,
        *,
        tool_calls: list[dict[str, Any]] | None = None,
        tool_call_id: str | None = None,
        supersede_draft_for: dict[str, Any] | None = None,
    ) -> Any:
        """Ordinary messages delegate to append_message. Web requests also retire superseded reviews."""
        if supersede_draft_for is not None:
            from ..managers.agent_session_manager import agent_sessions

            if role != "user" or self.channel != "web" or tool_calls is not None or tool_call_id is not None:
                raise ValueError("invalid_web_request")
            row, self.state = await agent_sessions.append_web_request(self.id, content, supersede_draft_for)
            return row
        return await self.append_message(role, content, tool_calls=tool_calls, tool_call_id=tool_call_id)

    async def touch(self) -> None:
        """Record activity (used for idle detection / retention)."""
        from ..managers.agent_session_manager import agent_sessions

        await agent_sessions.touch(self.id)

    async def history(self, *, through_id: int | None = None, resume_from: int | None = None) -> list[dict[str, Any]]:
        """Recent turns of the conversation as OpenAI-style messages."""
        from app.agent.context import ResumedMessages, summary
        from app.agent.session import load_history

        from ..managers.agent_message_manager import agent_messages

        older, rows = await agent_messages.context_snapshot(
            self.id, settings.AGENT_HISTORY_LIMIT, through_id, resume_from=resume_from
        )
        if through_id is not None and (not rows or rows[-1].id != through_id):
            return []
        messages = await load_history(self, rows=rows)
        if older:
            checkpoint = f"through #{older[-1].id}"
            messages.insert(0, summary(checkpoint, [f"{r.role}: {r.content}" for r in older]))
        if resume_from is not None:
            # Count user boundaries from the end: normalization can omit orphan tools.
            later = sum(row.role == "user" and row.id > resume_from for row in rows)
            starts = [i for i, message in enumerate(messages) if message["role"] == "user"]
            return ResumedMessages(messages, starts[-1 - later] if len(starts) > later else 0)
        return messages
