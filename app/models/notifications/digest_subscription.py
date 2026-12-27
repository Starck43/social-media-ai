"""Task subscriptions, immutable delivery batches and staged native occurrences."""

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import settings
from app.models.base import Base, TenantScopedMixin, TimestampMixin

S = settings.DB_SCHEMA


class DigestSubscription(Base, TenantScopedMixin, TimestampMixin):
    # Only the lifecycle services may change schedule ownership or remove subscription history.
    __allow_direct_write__ = False
    __tablename__ = "digest_subscriptions"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "task_id"], [f"{S}.tasks.tenant_id", f"{S}.tasks.id"], ondelete="CASCADE"),
        UniqueConstraint("tenant_id", "task_id", name="uq_digest_subscription_task"),
        UniqueConstraint("tenant_id", "id", name="uq_digest_subscription_scope"),
        UniqueConstraint("schedule_id", name="uq_digest_subscription_schedule"),
        CheckConstraint("period IN ('day','week','month')", name="ck_digest_subscription_period"),
        CheckConstraint(
            "(native_epoch IS NULL AND native_due_at IS NULL AND native_timezone IS NULL AND native_last_job_id IS NULL)"
            " OR (native_epoch IS NOT NULL AND native_due_at IS NOT NULL AND native_timezone IS NOT NULL)",
            name="ck_digest_subscription_native_cursor",
        ),
        {"schema": S},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int]
    schedule_id: Mapped[int | None] = mapped_column()
    creator_id: Mapped[int | None] = mapped_column(ForeignKey(f"{S}.users.id", ondelete="SET NULL"))
    period: Mapped[str] = mapped_column(String(10))
    is_active: Mapped[bool] = mapped_column(default=True)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_analysis_id: Mapped[int | None]
    last_error: Mapped[str | None] = mapped_column(Text)
    native_epoch: Mapped[str | None] = mapped_column(String(32))
    native_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    native_timezone: Mapped[str | None] = mapped_column(String(100))
    native_last_job_id: Mapped[int | None]
    protected_handoff: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class DigestSubscriptionBatch(Base, TenantScopedMixin, TimestampMixin):
    __tablename__ = "digest_subscription_batches"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "subscription_id"],
            [f"{S}.digest_subscriptions.tenant_id", f"{S}.digest_subscriptions.id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("subscription_id", "period_start", "period_end", name="uq_digest_subscription_window"),
        {"schema": S},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    subscription_id: Mapped[int]
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    analysis_ids: Mapped[list] = mapped_column(JSON, default=list)
    run_id: Mapped[int | None] = mapped_column(ForeignKey(f"{S}.digest_runs.id", ondelete="NO ACTION"))
    # Cleared together with the snapshot when queue history is pruned.
    delivery_job_id: Mapped[int | None] = mapped_column(unique=True)
    generation: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    error: Mapped[str | None] = mapped_column(Text)


class DigestSubscriptionOccurrence(Base):
    """Bind an exact scheduled instant and one batch to a durable admission.

    Numeric job, actor and compatibility schedule IDs survive queue/alias
    retention. They grant no authority without fresh independent row checks.
    """

    __tablename__ = "digest_subscription_occurrences"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "subscription_id"],
            [f"{S}.digest_subscriptions.tenant_id", f"{S}.digest_subscriptions.id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("tenant_id", "subscription_id", "due_at", name="uq_digest_subscription_occurrence"),
        {"schema": S},
    )
    job_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    tenant_id: Mapped[int]
    subscription_id: Mapped[int]
    task_id: Mapped[int]
    creator_id: Mapped[int]
    schedule_id: Mapped[int]
    epoch: Mapped[str] = mapped_column(String(32))
    period: Mapped[str] = mapped_column(String(10))
    timezone_name: Mapped[str] = mapped_column(String(100))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    batch_id: Mapped[int | None]


class DigestDeliveryReceipt(Base):
    """Scoped proof without user content or cascading job/task references."""

    __tablename__ = "digest_delivery_receipts"
    __table_args__ = (
        Index(
            "uq_digest_delivery_due",
            "tenant_id",
            "subscription_id",
            "due_at",
            unique=True,
            postgresql_where=text("state <> 'cancelled'"),
        ),
        {"schema": S},
    )
    job_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    tenant_id: Mapped[int] = mapped_column(ForeignKey(f"{S}.tenants.id", ondelete="CASCADE"))
    subscription_id: Mapped[int]
    task_id: Mapped[int]
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    next_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
