"""Initiator-scoped review of a local address-book merge."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantScopedMixin
from app.models.contacts.core import S, contact_fk


class ContactMergeDecision(Base, TenantScopedMixin):
    __tablename__ = "contact_merge_decisions"
    __table_args__ = (
        contact_fk("source_contact_id"),
        contact_fk("target_contact_id"),
        CheckConstraint("source_contact_id != target_contact_id", name="ck_contact_decision_distinct"),
        CheckConstraint(
            "state IN ('pending', 'approved', 'rejected', 'stale')",
            name="ck_contact_decision_state",
        ),
        Index("ix_contact_decision_actor", "tenant_id", "actor_id", "state", "id"),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey(f"{S}.users.id", ondelete="CASCADE"), nullable=False)
    source_contact_id: Mapped[int] = mapped_column(Integer, nullable=False)
    target_contact_id: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
