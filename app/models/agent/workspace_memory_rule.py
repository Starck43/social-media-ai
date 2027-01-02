"""Explicit editable workspace & personal memory rules (P23-T53).

Separates shared team rules (`visibility='team'`, `owner_user_id IS NULL`) from
private per-user preferences (`visibility='personal'`, `owner_user_id IS NOT NULL`).
"""

from __future__ import annotations

from sqlalchemy import Boolean, CheckConstraint, Column, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped

from app.core.config import settings

from ..base import Base, TenantScopedMixin, TimestampMixin

MEMORY_VISIBILITIES: tuple[str, ...] = ("team", "personal")
MEMORY_CATEGORIES: tuple[str, ...] = (
    "operations",
    "communication",
    "finance",
    "style",
    "contacts",
    "general",
)


class WorkspaceMemoryRule(Base, TenantScopedMixin, TimestampMixin):
    """Explicit editable memory rule injected into agent prompts and Morning Brief."""

    __tablename__ = "workspace_memory_rules"
    __table_args__ = (
        CheckConstraint(
            "visibility IN ('team', 'personal')",
            name="ck_workspace_memory_rules_visibility",
        ),
        CheckConstraint(
            "(visibility = 'team' AND owner_user_id IS NULL) OR "
            "(visibility = 'personal' AND owner_user_id IS NOT NULL)",
            name="ck_workspace_memory_rules_owner_scope",
        ),
        CheckConstraint(
            "category IN ('operations', 'communication', 'finance', 'style', 'contacts', 'general')",
            name="ck_workspace_memory_rules_category",
        ),
        Index("ix_workspace_memory_rules_tenant_vis_active", "tenant_id", "visibility", "is_active"),
        Index("ix_workspace_memory_rules_tenant_owner_vis", "tenant_id", "owner_user_id", "visibility"),
        {"schema": settings.DB_SCHEMA},
    )

    id: Mapped[int] = Column(Integer, primary_key=True)
    visibility: Mapped[str] = Column(
        String(16),
        nullable=False,
        default="team",
        server_default="team",
        comment="team (shared workspace rule) | personal (private per-user preference)",
    )
    owner_user_id: Mapped[int | None] = Column(
        Integer,
        ForeignKey(f"{settings.DB_SCHEMA}.users.id", ondelete="CASCADE"),
        nullable=True,
        comment="Set for personal rules; NULL for team rules",
    )
    category: Mapped[str] = Column(
        String(32),
        nullable=False,
        default="general",
        server_default="general",
    )
    rule_text: Mapped[str] = Column(Text, nullable=False)
    is_active: Mapped[bool] = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    created_by_user_id: Mapped[int | None] = Column(
        Integer,
        ForeignKey(f"{settings.DB_SCHEMA}.users.id", ondelete="SET NULL"),
        nullable=True,
    )
    updated_by_user_id: Mapped[int | None] = Column(
        Integer,
        ForeignKey(f"{settings.DB_SCHEMA}.users.id", ondelete="SET NULL"),
        nullable=True,
    )

    def __str__(self) -> str:
        return f"WorkspaceMemoryRule[{self.visibility}:{self.category}]#{self.id}"
