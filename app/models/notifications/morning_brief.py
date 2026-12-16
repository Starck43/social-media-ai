"""Independent settings and signed slots for the inbox-only morning brief pilot."""

from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, ForeignKeyConstraint, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import settings
from app.models.base import Base, TenantScopedMixin

S = settings.DB_SCHEMA


class MorningBriefSettings(Base, TenantScopedMixin):
    __tablename__ = "morning_brief_settings"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_brief_settings_recipient"),
        UniqueConstraint("tenant_id", "id", "user_id", name="uq_brief_settings_scope"),
        CheckConstraint("revision > 0 AND days BETWEEN 1 AND 31", name="ck_brief_settings_shape"),
        CheckConstraint(
            "((enabled AND inbox_consent AND next_due_at IS NOT NULL)"
            " OR (NOT enabled AND NOT inbox_consent AND next_due_at IS NULL))",
            name="ck_brief_settings_consent",
        ),
        {"schema": S},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey(f"{S}.users.id", ondelete="CASCADE"))
    revision: Mapped[int]
    local_time: Mapped[str] = mapped_column(String(5))
    timezone_name: Mapped[str] = mapped_column(String(100))
    days: Mapped[int]
    enabled: Mapped[bool]
    inbox_consent: Mapped[bool]
    next_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MorningBriefOccurrence(Base):
    __tablename__ = "morning_brief_occurrences"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "settings_id", "user_id"],
            [
                f"{S}.morning_brief_settings.tenant_id",
                f"{S}.morning_brief_settings.id",
                f"{S}.morning_brief_settings.user_id",
            ],
            ondelete="CASCADE",
        ),
        UniqueConstraint("tenant_id", "user_id", "local_date", name="uq_brief_occurrence_local_date"),
        UniqueConstraint("job_id", name="uq_brief_occurrence_job"),
        {"schema": S},
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int]
    settings_id: Mapped[int]
    user_id: Mapped[int]
    settings_revision: Mapped[int]
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    local_date: Mapped[date] = mapped_column(Date)
    intent_token: Mapped[str] = mapped_column(String(2048))
    # Retain numeric identities through ordinary queue and inbox retention.
    job_id: Mapped[int]
    notification_id: Mapped[int | None]
