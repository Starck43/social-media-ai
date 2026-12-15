from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, relationship

from ...core.config import settings
from ...core.decorators import app_label
from ...types import AgentActionType, BotTriggerType
from ..base import Base, TenantScopedMixin, TimestampMixin

if TYPE_CHECKING:
    from ..analysis.agent_scenario import AgentScenario
    from ..collection.source import Source
    from ..managers.agent_task_manager import AgentTaskManager
    from ..tenancy.tenant import Tenant


# Many-to-many between tasks and sources (replaces the old payload["source_ids"] list)
agent_task_sources = Table(
    "agent_task_sources",
    Base.metadata,
    Column(
        "agent_task_id",
        Integer,
        ForeignKey(f"{settings.DB_SCHEMA}.agent_tasks.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("source_id", Integer, ForeignKey(f"{settings.DB_SCHEMA}.sources.id", ondelete="CASCADE"), primary_key=True),
    schema=settings.DB_SCHEMA,
)


@app_label("scheduling")
class AgentTask(Base, TenantScopedMixin, TimestampMixin):
    """Cron-based task that enqueues background jobs (collect/prune/digest/analyze/learn/reflect)."""

    __tablename__ = "agent_tasks"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_agent_task_tenant_name"),
        UniqueConstraint("tenant_id", "launch_key", name="uq_agent_task_tenant_launch_key"),
        Index("ix_agent_tasks_tenant_id", "tenant_id"),
        Index("idx_agent_tasks_next_run_at", "next_run_at"),
        {"schema": settings.DB_SCHEMA},
    )

    id: Mapped[int] = Column(Integer, primary_key=True)
    name: Mapped[str] = Column(String(100), nullable=False)

    # A one-off task can retain a launch receipt after the corresponding job
    # is pruned. These fields are assigned only by the trusted launch service.
    launch_key: Mapped[str | None] = Column(String(64), nullable=True)
    launch_fingerprint: Mapped[str | None] = Column(String(64), nullable=True)
    launch_job_id: Mapped[int | None] = Column(Integer, nullable=True)

    cron_expr: Mapped[str] = Column(String(100), nullable=False)  # 5-field cron expression
    # Job type to enqueue: simple names plus dotted dispatch keys such as
    # 'comms.outbox.dispatch' and 'documents.approvals.expire' (P8-T51).
    job_type: Mapped[str] = Column(String(64), nullable=False)
    # Job payload: {"period": "week", "tracked_users": ["vk:1"], "keywords_list": [...], ...}
    # Selection (tracked users, text scope) lives here, not on a source or a
    # scenario: docs/connectors/COLLECTION.md#task-selection-contract.
    payload: Mapped[dict[str, Any]] = Column(JSON, default=dict, nullable=False, server_default=text("'{}'::json"))
    is_active: Mapped[bool] = Column(Boolean, default=True, nullable=False, server_default="true")
    next_run_at: Mapped[datetime | None] = Column(DateTime(timezone=True), nullable=True)
    last_run_at: Mapped[datetime | None] = Column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str] = Column(String(20), nullable=True)  # ok | failed | skipped
    last_error: Mapped[str] = Column(Text, nullable=True)

    # ── Trigger and action configuration ──────────────────────────────────────
    # These live on the task, not the scenario. A scenario says *how to analyse*
    # a piece of content and is meant to be reused; *whether to act on it* belongs
    # to the run that produced the analysis — two tasks sharing one scenario may
    # want different keywords, different actions and different safety limits.

    trigger_type: Mapped[BotTriggerType | None] = BotTriggerType.sa_column(
        type_name="bot_trigger_type", nullable=True, store_as_name=True
    )
    # Parameters for trigger evaluation (keywords, threshold, spike multiplier...)
    trigger_config: Mapped[dict[str, Any]] = Column(JSON, nullable=True, default=dict)

    action_type: Mapped[AgentActionType | None] = AgentActionType.sa_column(
        type_name="bot_action_type", nullable=True, store_as_name=True
    )

    # Guards for action safety
    rate_limit_per_hour: Mapped[int | None] = Column(
        Integer, nullable=True, comment="Max actions per hour for this task"
    )
    cooldown_seconds: Mapped[int | None] = Column(Integer, nullable=True, comment="Min seconds between actions")
    # Whether this task only rehearses: collect/analyze report what would happen
    # without staging raw rows or calling a model. Set by an admin on the task
    # form, and available as `--dry-on` in the CLI. Never a side effect of an
    # unrelated run.
    dry_run: Mapped[bool] = Column(Boolean, nullable=False, default=False, server_default="false")

    # Owning workspace (tenant);
    tenant: Mapped["Tenant"] = relationship("Tenant")

    # Reusable scenario applied when this task runs (the scenario lives on the
    # task, not the source — a source may be reused across tasks with different
    # scenarios; the workspace default is the fallback for taskless runs)
    agent_scenario_id: Mapped[int | None] = Column(
        Integer,
        ForeignKey(f"{settings.DB_SCHEMA}.agent_scenarios.id", ondelete="SET NULL"),
        nullable=True,
    )
    agent_scenario: Mapped["AgentScenario | None"] = relationship(
        "AgentScenario",
        back_populates="agent_tasks",
    )

    # Sources this task operates on (many-to-many). Empty = all active sources.
    sources: Mapped[list["Source"]] = relationship(
        "Source",
        secondary=agent_task_sources,
        backref="agent_tasks",
    )

    if TYPE_CHECKING:
        from ..managers.base_manager import BaseManager

        objects: ClassVar[AgentTaskManager | BaseManager]
    else:
        objects: ClassVar = None

    def __str__(self) -> str:
        return f"{self.name} ({self.cron_expr})"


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
