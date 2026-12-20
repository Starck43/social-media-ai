"""Independent maintenance cursors and append-only payer decisions."""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped

from ...core.config import settings
from ..base import Base, TenantScopedMixin


class MaintenanceSchedule(Base, TenantScopedMixin):
    """Independent poller cursor. Only transferred rows carry an inactive legacy alias."""

    __tablename__ = "maintenance_schedules"
    __table_args__ = (
        Index("ix_maintenance_due", "tenant_id", "next_run_at", "id", postgresql_where=text("enabled IS TRUE")),
        UniqueConstraint("tenant_id", "name", name="uq_maintenance_workspace_name"),
        UniqueConstraint("legacy_id", name="uq_maintenance_legacy"),
        {"schema": settings.DB_SCHEMA},
    )
    id: Mapped[int] = Column(Integer, Identity(), primary_key=True)
    legacy_id: Mapped[int | None] = Column(Integer)
    legacy_receipt: Mapped[bool] = Column(Boolean, nullable=False, server_default="false")
    legacy_consent_id: Mapped[int | None] = Column(Integer)
    last_consent_id: Mapped[int | None] = Column(Integer)
    name: Mapped[str] = Column(String(100), nullable=False)
    definition_hash: Mapped[str] = Column(String(64), nullable=False)
    enabled: Mapped[bool] = Column(Boolean, nullable=False)
    next_run_at: Mapped[datetime] = Column(DateTime(timezone=True), nullable=False)
    last_run_at: Mapped[datetime | None] = Column(DateTime(timezone=True))
    last_job_id: Mapped[int | None] = Column(Integer)
    last_checked_at: Mapped[datetime | None] = Column(DateTime(timezone=True))
    last_skip_reason: Mapped[str | None] = Column(String(32))


class MaintenanceConsent(Base):
    """Append-only self-consent. Preserve its scope after a cursor is retired."""

    __tablename__ = "maintenance_consents"
    __table_args__ = (
        Index("ix_maintenance_consent_current", "tenant_id", "schedule_id", "id"),
        {"schema": settings.DB_SCHEMA},
    )
    id: Mapped[int] = Column(Integer, Identity(), primary_key=True)
    tenant_id: Mapped[int] = Column(
        Integer, ForeignKey(f"{settings.DB_SCHEMA}.tenants.id", ondelete="RESTRICT"), nullable=False
    )
    schedule_id: Mapped[int] = Column(Integer, nullable=False)
    payer_user_id: Mapped[int] = Column(
        Integer, ForeignKey(f"{settings.DB_SCHEMA}.users.id", ondelete="RESTRICT"), nullable=False
    )
    revoked: Mapped[bool] = Column(Boolean, nullable=False)
    recorded_at: Mapped[datetime] = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
