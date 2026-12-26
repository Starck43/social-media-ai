from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    event,
    inspect,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from ...core.config import settings
from ...core.decorators import app_label
from ...types import SourceType
from ..base import Base, TenantScopedMixin, TimestampMixin

if TYPE_CHECKING:
    from .. import AIAnalytics, Platform, Tenant
    from ..managers.source_manager import SourceManager


@app_label("collection")
class SocialSource(Base, TenantScopedMixin, TimestampMixin):
    __tablename__ = "social_sources"
    # Only the registered writer validates a schedule owner. Never override tenant scope via the relationship.
    __read_only_fields__ = ("owner_task_id", "owner_card_id", "lane_private", "tenant")

    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_source_tenant_id"),
        UniqueConstraint(
            "tenant_id",
            "platform_id",
            "external_id",
            name="uq_source_tenant_platform_external",
        ),
        Index("ix_sources_tenant_id", "tenant_id"),
        Index("idx_sources_platform_id", "platform_id"),
        Index("idx_sources_external_id", "external_id"),
        Index("idx_sources_last_checked", "last_checked"),
        Index("ix_sources_owner_task_id", "owner_task_id"),
        ForeignKeyConstraint(
            ["tenant_id", "owner_card_id"],
            [f"{settings.DB_SCHEMA}.tasks.tenant_id", f"{settings.DB_SCHEMA}.tasks.id"],
            name="fk_source_owner_card",
            ondelete="SET NULL (owner_card_id)",
        ),
        Index("ix_source_owner_card", "tenant_id", "owner_card_id"),
        CheckConstraint(
            "(owner_task_id IS NULL OR owner_card_id IS NULL) AND "
            "(CASE WHEN lane_private THEN (owner_task_id IS NOT NULL OR NOT is_active) "
            "ELSE owner_task_id IS NULL AND owner_card_id IS NULL END)",
            name="ck_source_lane_lifetime",
        ),
        Index("ix_sources_owner_user_id", "owner_user_id"),
        {"schema": settings.DB_SCHEMA},
    )

    id: Mapped[int] = mapped_column(primary_key=True)  # Тип выводится автоматически
    platform_id: Mapped[int] = mapped_column(
        ForeignKey(f"{settings.DB_SCHEMA}.platforms.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)  # String(255) нужен для длины
    source_type: Mapped[SourceType] = SourceType.sa_column(type_name="source_type", nullable=False, store_as_name=True)
    external_id: Mapped[str] = mapped_column(String(100), nullable=False)  # String(100) для длины
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_checked: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # High-water mark of the newest ingested item for push-based sources
    # (Telegram Bot API): lets ingest skip replayed updates after a restart.
    last_item_id: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        comment="Watermark of the newest ingested item for push-based sources (Telegram Bot API)",
    )
    # A query lane owns a task-scoped SocialSource so staged rows and analytics keep a
    # stable source_id. Such a row is hidden from the global source list and is
    # excluded from the empty-set/all-active fallback; known walls keep NULL.
    owner_task_id: Mapped[int | None] = mapped_column(
        nullable=True,
        comment="Task-scoped query lane; hidden from the global source list",
    )
    # Privacy outlives either owner. Canonical lanes stay dormant during expansion.
    lane_private: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    owner_card_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The member whose personal credential the source collects with. Set from the
    # authenticated actor on creation and never from client input: a workspace may
    # only collect with a token its own member granted. NULL means no personal
    # credential at all (service credential only) — never "borrow the owner's".
    # `ON DELETE SET NULL` keeps the source and its history when an account goes.
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey(f"{settings.DB_SCHEMA}.users.id", ondelete="SET NULL"),
        nullable=True,
        comment="Member whose personal L2 credential this source collects with; NULL = service-only",
    )

    # Relationships
    platform: Mapped["Platform"] = relationship("Platform", back_populates="sources")

    # Owning workspace (tenant)
    tenant: Mapped["Tenant"] = relationship("Tenant")

    # Reverse relation for analytics entries created for this source
    analytics: Mapped[list["AIAnalytics"]] = relationship(
        "AIAnalytics",
        back_populates="source",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    # Manager will be set after class definition
    if TYPE_CHECKING:
        objects: ClassVar[SourceManager]
    else:
        objects: ClassVar = None

    @classmethod
    def __direct_delete_filter__(cls):
        """Private history requires the source deletion service, even after its owner disappears."""
        return cls.lane_private.is_(False)

    @classmethod
    def in_directory(cls):
        """Only concrete resources count toward the user's source limit."""
        return cls.source_type != SourceType.SEARCH

    @classmethod
    def available_for_task_binding(cls, tenant_id: int):
        """Base SQL scope for canonical reads. Actor, grant and platform checks still apply."""
        return (
            (cls.tenant_id == tenant_id)
            & cls.is_active.is_(True)
            & cls.owner_task_id.is_(None)
            & cls.lane_private.is_(False)
        )

    def __str__(self) -> str:
        return f"{self.name} ({self.external_id})"

    @staticmethod
    def _clean_external_id(external_id: str) -> str:
        """Extract username/ID from URL."""
        if not external_id:
            return external_id

        # Remove everything before the last slash
        return external_id.rstrip("/").split("/")[-1]

    @validates("external_id")
    def validate_external_id(self, _: str, external_id: str) -> str:
        """Clean up external_id before validation."""
        return self._clean_external_id(external_id)

    @property
    def platform_url(self) -> str:
        return f"{self.platform.base_url}/{self.external_id}"


@event.listens_for(Base.metadata, "before_create")
def _protect_source_rename(metadata, connection, *, tables, **kwargs):
    table = SocialSource.__table__
    if table in tables and inspect(connection).has_table("sources", schema=connection.schema_for_object(table)):
        raise RuntimeError("Migrate sources to social_sources before creating tables")


# Existing imports and serialized class references use the same mapper.
Source = SocialSource
