"""Workspace notification feed row (shared read state, generic entity attribution)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import TYPE_CHECKING, ClassVar

from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped

from ...core.config import settings
from ...core.decorators import app_label
from ...types import NotificationType
from ..base import Base, TenantScopedMixin, TimestampMixin

if TYPE_CHECKING:
    from ..managers.notification_manager import NotificationManager


QUOTA_ENTITIES = ("managed_quota", "search_quota")


def outcome_run_id(key: str | None) -> int | None:
    """Resolve the immutable outcome key shared by old and new task receipts."""
    match = re.fullmatch(r"task-run:([1-9][0-9]{0,9}):outcome", key or "")
    return int(match[1]) if match and int(match[1]) <= 2_147_483_647 else None


@app_label("notifications")
class Notification(Base, TenantScopedMixin, TimestampMixin):
    __tablename__ = "notifications"
    __table_args__ = (
        Index(
            "ix_commitment_event",
            "tenant_id",
            "related_entity_id",
            postgresql_where=text("related_entity_type = 'commitment_reminder'"),
        ),
        Index("ix_notifications_incident", "tenant_id", "related_entity_type", "related_entity_id"),
        Index("ix_notifications_tenant_id", "tenant_id"),
        Index(
            "uq_notifications_tenant_dedup",
            "tenant_id",
            "dedup_key",
            unique=True,
            postgresql_where=text("dedup_key IS NOT NULL"),
        ),
        CheckConstraint("severity IN ('info', 'warning', 'action_required')", name="ck_notifications_severity"),
        {"schema": settings.DB_SCHEMA},
    )

    id: Mapped[int] = Column(Integer, primary_key=True)
    title: Mapped[str] = Column(String(200), nullable=False)
    message: Mapped[str] = Column(Text, nullable=False)
    # Native PostgreSQL enum `notification_type`, stored as member names (REPORT_READY, ...).
    notification_type: Mapped[NotificationType] = NotificationType.sa_column(
        type_name="notification_type", store_as_name=True
    )
    severity: Mapped[str] = Column(String(20), nullable=False, default="info", server_default="info")
    dedup_key: Mapped[str | None] = Column(String(200), nullable=True)
    expires_at: Mapped[datetime | None] = Column(DateTime(timezone=True), nullable=True)
    occurrences: Mapped[int] = Column(Integer, nullable=False, server_default="1")
    resolved_at: Mapped[datetime | None] = Column(DateTime(timezone=True))
    # Legacy archive flag only. Personal inbox acknowledgements live in receipts.
    is_read: Mapped[bool] = Column(Boolean, default=False)
    # Generic attribution ('source', 'task', 'platform', ...), not a foreign key.
    related_entity_type: Mapped[str | None] = Column(String(50))
    related_entity_id: Mapped[int | None] = Column(Integer)

    @classmethod
    def workspace_visible(cls):
        """Private budget messages are only available via a personal receipt."""
        entity = cls.related_entity_type
        return entity.is_(None) | entity.not_in(QUOTA_ENTITIES)

    # Bound once by app.models.bootstrap after every mapper is registered.
    if TYPE_CHECKING:
        objects: ClassVar[NotificationManager]
    else:
        objects: ClassVar = None


class NotificationReplay(Base):
    """Immutable key and digest survive physical removal of the message."""

    __tablename__ = "notification_replays"
    tenant_id: Mapped[int] = Column(
        Integer, ForeignKey(f"{settings.DB_SCHEMA}.tenants.id", ondelete="CASCADE"), primary_key=True
    )
    dedup_key: Mapped[str] = Column(String(200), primary_key=True)
    fingerprint: Mapped[str] = Column(String(64), nullable=False)
    event_id: Mapped[int] = Column(Integer, nullable=False)


class NotificationCleanup(Base):
    __tablename__ = "notification_cleanup"
    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=False)
    completed_at: Mapped[datetime] = Column(DateTime(timezone=True), nullable=False)
