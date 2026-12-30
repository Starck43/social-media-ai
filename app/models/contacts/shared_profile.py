"""A deliberate, revocable link to one admitted provider observation."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantScopedMixin, TimestampMixin
from app.models.contacts.core import S, contact_fk


class SharedContactProfile(Base, TenantScopedMixin, TimestampMixin):
    __tablename__ = "shared_contact_profiles"
    __table_args__ = (
        contact_fk(),
        contact_fk("source_contact_id"),
        ForeignKeyConstraint(
            ("tenant_id", "connection_id"),
            (f"{S}.workspace_connections.tenant_id", f"{S}.workspace_connections.id"),
            ondelete="CASCADE",
        ),
        # The source message is never moved or relinked. Erasing evidence removes the share.
        ForeignKeyConstraint(
            ("tenant_id", "message_id"),
            (f"{S}.unified_messages.tenant_id", f"{S}.unified_messages.id"),
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "state IN ('pending', 'applied', 'revoked', 'expired', 'stale')", name="ck_shared_contact_profile_state"
        ),
        Index(
            "uq_shared_profile_live_evidence",
            "tenant_id",
            "connection_id",
            "peer_key",
            unique=True,
            postgresql_where=text("state IN ('pending','applied')"),
        ),
        Index("ix_shared_profile_contact", "tenant_id", "contact_id"),
        {"schema": S},
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ref: Mapped[str] = mapped_column(String(36), unique=True, nullable=False)
    grantor_id: Mapped[int] = mapped_column(ForeignKey(f"{S}.users.id", ondelete="CASCADE"), nullable=False)
    connection_id: Mapped[int] = mapped_column(Integer, nullable=False)
    message_id: Mapped[int] = mapped_column(Integer, nullable=False)
    contact_id: Mapped[int] = mapped_column(Integer, nullable=False)
    source_contact_id: Mapped[int] = mapped_column(Integer, nullable=False)
    peer_key: Mapped[str] = mapped_column(String(128), nullable=False)
    account_pin: Mapped[str] = mapped_column(String(64), nullable=False)
    history_pin: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_snapshot: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    applied_key: Mapped[str | None] = mapped_column(String(128))
