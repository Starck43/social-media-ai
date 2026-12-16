"""Internal Cases comparison snapshots, without a generic CRUD resource."""

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import settings
from app.models.base import Base, TenantScopedMixin

S = settings.DB_SCHEMA


class CaseComparisonRevision(Base, TenantScopedMixin):
    __tablename__ = "case_comparison_revisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "case_evidence_id"],
            [f"{S}.knowledge_snippets.tenant_id", f"{S}.knowledge_snippets.id"],
            name="fk_case_comparison_evidence",
            ondelete="CASCADE",
        ),
        UniqueConstraint("tenant_id", "case_evidence_id", "snapshot_hash", name="uq_case_comparison_snapshot"),
        Index("ix_case_comparison_latest", "tenant_id", "case_evidence_id", "sku", "id"),
        CheckConstraint("snapshot_hash ~ '^sha256:[0-9a-f]{64}$'", name="ck_case_comparison_hash"),
        CheckConstraint("jsonb_typeof(snapshot) = 'object'", name="ck_case_comparison_snapshot_object"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    case_evidence_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_by: Mapped[int | None] = mapped_column(ForeignKey(f"{S}.users.id", ondelete="SET NULL"))
    sku: Mapped[str] = mapped_column(String(120), nullable=False)
    snapshot_hash: Mapped[str] = mapped_column(String(71), nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
