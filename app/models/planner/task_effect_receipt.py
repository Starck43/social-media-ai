"""Private non-billable native rehearsal reservations; never a generic resource."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantScopedMixin
from app.models.planner.task import S

EFFECT_STATES = (
    "(state = 'reserved' AND started_at IS NULL AND settled_at IS NULL)"
    " OR (state = 'started' AND started_at IS NOT NULL AND settled_at IS NULL)"
    " OR (state = 'settled' AND started_at IS NOT NULL AND settled_at IS NOT NULL)"
)


class TaskEffectReceipt(Base, TenantScopedMixin):
    # No permission label or generic manager. Canonical numerical provenance is
    # retained even if operational Job/Run rows are later pruned.
    __tablename__ = "task_effect_receipts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "effect_key", name="uq_task_effect_receipt_key"),
        CheckConstraint(EFFECT_STATES, name="ck_task_effect_receipt_state"),
        Index("ix_task_effect_receipt_task_time", "tenant_id", "task_id", "reserved_at"),
        {"schema": S},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int]
    run_id: Mapped[int]
    revision: Mapped[int]
    principal_id: Mapped[int]
    job_id: Mapped[int]
    claim_attempt: Mapped[int]
    claim_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    step_name: Mapped[str] = mapped_column(String(64))
    effect_key: Mapped[str] = mapped_column(String(64))
    intent_digest: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(12))
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
