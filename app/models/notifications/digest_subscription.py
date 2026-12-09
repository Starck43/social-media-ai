"""Task subscriptions and immutable delivery batches; schedules use AgentTask."""

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import settings
from app.models.base import Base, TenantScopedMixin, TimestampMixin

S = settings.DB_SCHEMA


class DigestSubscription(Base, TenantScopedMixin, TimestampMixin):
    __tablename__ = "digest_subscriptions"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "task_id"], [f"{S}.tasks.tenant_id", f"{S}.tasks.id"], ondelete="CASCADE"),
        UniqueConstraint("tenant_id", "task_id", name="uq_digest_subscription_task"),
        UniqueConstraint("tenant_id", "id", name="uq_digest_subscription_scope"),
        UniqueConstraint("schedule_id", name="uq_digest_subscription_schedule"),
        CheckConstraint("period IN ('day','week','month')", name="ck_digest_subscription_period"),
        {"schema": S},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int]
    schedule_id: Mapped[int] = mapped_column(ForeignKey(f"{S}.agent_tasks.id", ondelete="NO ACTION"))
    creator_id: Mapped[int | None] = mapped_column(ForeignKey(f"{S}.users.id", ondelete="SET NULL"))
    period: Mapped[str] = mapped_column(String(10))
    is_active: Mapped[bool] = mapped_column(default=True)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_analysis_id: Mapped[int | None]
    last_error: Mapped[str | None] = mapped_column(Text)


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
    generation: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    error: Mapped[str | None] = mapped_column(Text)
