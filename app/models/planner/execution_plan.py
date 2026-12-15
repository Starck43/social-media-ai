"""Append-only execution plan revisions and typed target references."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantScopedMixin
from app.models.planner.task import S


class TaskPlanRevision(Base, TenantScopedMixin):
    __tablename__ = "task_plan_revisions"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "task_id"], [f"{S}.tasks.tenant_id", f"{S}.tasks.id"], ondelete="CASCADE"),
        CheckConstraint("revision > 0", name="ck_task_plan_revision_positive"),
        {"schema": S},
    )

    tenant_id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    scheduled_principal_id: Mapped[int | None] = mapped_column(ForeignKey(f"{S}.users.id", ondelete="SET NULL"))
    definition_encrypted: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# Deleted targets leave an empty FK and a historical encrypted definition.
# Resolution requires both the original identity and its surviving typed link.
BINDING_TARGET_CHECK = (
    "(kind = 'social_source' AND connection_id IS NULL) "
    "OR (kind IN ('mail_folder', 'disk_folder', 'crm') AND source_id IS NULL)"
)


class TaskPlanBinding(Base, TenantScopedMixin):
    __tablename__ = "task_bindings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "task_id", "revision"],
            [
                f"{S}.task_plan_revisions.tenant_id",
                f"{S}.task_plan_revisions.task_id",
                f"{S}.task_plan_revisions.revision",
            ],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "source_id"],
            [f"{S}.sources.tenant_id", f"{S}.sources.id"],
            name="fk_task_binding_source_scope",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "connection_id"],
            [f"{S}.workspace_connections.tenant_id", f"{S}.workspace_connections.id"],
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint(BINDING_TARGET_CHECK, name="ck_task_binding_target_kind"),
        Index("ix_task_binding_source", "source_id"),
        Index("ix_task_binding_connection", "connection_id"),
        {"schema": S},
    )

    tenant_id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(24))
    source_id: Mapped[int | None] = mapped_column(ForeignKey(f"{S}.sources.id", ondelete="SET NULL"))
    connection_id: Mapped[int | None] = mapped_column(ForeignKey(f"{S}.workspace_connections.id", ondelete="SET NULL"))


class VKSearchConsentDraft(Base, TenantScopedMixin):
    """Dormant decision metadata. No runtime issuer, reader or access authority."""

    __tablename__ = "vk_search_consents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "task_id", "revision", "binding_name"],
            [f"{S}.task_bindings.{key}" for key in ("tenant_id", "task_id", "revision", "name")],
            name="fk_vk_search_consent_binding",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "source_id"],
            [f"{S}.sources.tenant_id", f"{S}.sources.id"],
            name="fk_vk_search_consent_source",
            ondelete="CASCADE",
        ),
        CheckConstraint("contract_version = 1", name="ck_vk_search_consent_version"),
        CheckConstraint(
            "expires_at > decided_at AND (withdrawn_at IS NULL OR withdrawn_at >= decided_at)",
            name="ck_vk_search_consent_times",
        ),
        CheckConstraint(
            "definition_sha256 ~ '^[0-9a-f]{64}$' AND authority_sha256 ~ '^[0-9a-f]{64}$' "
            "AND evidence_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_vk_search_consent_digests",
        ),
        Index("ix_vk_search_consent_binding", "tenant_id", "task_id", "revision", "binding_name"),
        Index("ix_vk_search_consent_source", "tenant_id", "source_id"),
        Index("ix_vk_search_consent_credential", "credential_id"),
        Index("ix_vk_search_consent_principal", "principal_id"),
        Index("ix_vk_search_consent_reviewer", "reviewer_id"),
        {"schema": S},
    )

    decision_id: Mapped[UUID] = mapped_column(primary_key=True)
    contract_version: Mapped[int]
    tenant_id: Mapped[int]
    task_id: Mapped[int]
    revision: Mapped[int]
    binding_name: Mapped[str] = mapped_column(String(64))
    source_id: Mapped[int]
    principal_id: Mapped[int] = mapped_column(ForeignKey(f"{S}.users.id", ondelete="CASCADE"))
    reviewer_id: Mapped[int] = mapped_column(ForeignKey(f"{S}.users.id", ondelete="CASCADE"))
    credential_id: Mapped[int] = mapped_column(ForeignKey(f"{S}.user_credentials.id", ondelete="CASCADE"))
    credential_epoch: Mapped[UUID]
    definition_sha256: Mapped[str] = mapped_column(String(64))
    authority_sha256: Mapped[str] = mapped_column(String(64))
    evidence_sha256: Mapped[str] = mapped_column(String(64))
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VKCustodyReceipt(Base, TenantScopedMixin):
    """One original tenure, one possible return. Intentionally no FK into legacy or deletable data."""

    __tablename__ = "vk_custody_receipts"
    __table_args__ = (
        Index("uq_vk_custody_direction", "tenant_id", "source_id", "reverse", unique=True),
        CheckConstraint(
            "operator_id <> reviewer_id AND challenge IS NULL AND first_due <= cursor_at AND "
            "(reverse OR (first_due = cursor_at AND settlement IS NULL)) AND "
            "(consumed_at IS NULL) = (consumed_xid IS NULL)",
            name="ck_vk_custody_receipt",
        ),
        {"schema": S},
    )

    tenant_id: Mapped[int] = mapped_column(nullable=False)
    decision_id: Mapped[UUID] = mapped_column(primary_key=True)
    reverse: Mapped[bool] = mapped_column(primary_key=True)
    source_id: Mapped[int]
    original_schedule: Mapped[int]
    task_id: Mapped[int]
    operator_id: Mapped[int]
    reviewer_id: Mapped[int]
    first_due: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    cursor_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consent_version: Mapped[str] = mapped_column(String(24))
    evidence: Mapped[str] = mapped_column(String(64))
    settlement: Mapped[str | None] = mapped_column(String(64))
    seal: Mapped[str] = mapped_column(String(64))
    challenge: Mapped[str | None] = mapped_column(String(64))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consumed_xid: Mapped[str | None] = mapped_column(String(24))
