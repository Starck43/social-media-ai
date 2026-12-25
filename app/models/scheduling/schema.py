"""Passive FK targets until issued schedules and source links can be dropped.

Importing the model package must resolve the historical FKs for metadata,
migration comparison and rollback without installing an executable mapper.
"""

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)

from ...core.config import settings
from ...types import AgentActionType, BotTriggerType
from ..base import Base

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


issued_schedules = Table(
    "agent_tasks",
    Base.metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(100), nullable=False),
    Column("launch_key", String(64)),
    Column("launch_fingerprint", String(64)),
    Column("launch_job_id", Integer),
    Column("cron_expr", String(100), nullable=False),
    Column("job_type", String(64), nullable=False),
    Column("payload", JSON, default=dict, nullable=False, server_default=text("'{}'::json")),
    Column("is_active", Boolean, default=True, nullable=False, server_default="true"),
    Column("next_run_at", DateTime(timezone=True)),
    Column("last_run_at", DateTime(timezone=True)),
    Column("last_status", String(20)),
    Column("last_error", Text),
    Column("trigger_type", BotTriggerType.sa_enum("bot_trigger_type", store_as_name=True)),
    Column("trigger_config", JSON, default=dict),
    Column("action_type", AgentActionType.sa_enum("bot_action_type", store_as_name=True)),
    Column("rate_limit_per_hour", Integer, comment="Max actions per hour for this task"),
    Column("cooldown_seconds", Integer, comment="Min seconds between actions"),
    Column("dry_run", Boolean, nullable=False, default=False, server_default="false"),
    Column("agent_scenario_id", Integer, ForeignKey(f"{settings.DB_SCHEMA}.agent_scenarios.id", ondelete="SET NULL")),
    Column("tenant_id", Integer, ForeignKey(f"{settings.DB_SCHEMA}.tenants.id", ondelete="CASCADE"), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
    UniqueConstraint("tenant_id", "name", name="uq_agent_task_tenant_name"),
    UniqueConstraint("tenant_id", "launch_key", name="uq_agent_task_tenant_launch_key"),
    Index("ix_agent_tasks_tenant_id", "tenant_id"),
    Index("idx_agent_tasks_next_run_at", "next_run_at"),
    schema=settings.DB_SCHEMA,
)
