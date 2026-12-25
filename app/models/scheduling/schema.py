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
    event,
    func,
    inspect,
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
    Column(
        "source_id",
        Integer,
        ForeignKey(f"{settings.DB_SCHEMA}.social_sources.id", ondelete="CASCADE"),
        primary_key=True,
    ),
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

# Fresh metadata installs still need these FK targets. A missing store in
# an existing installation is a migration boundary, even if just the link
# table is missing. Recreating empty links can widen an issued collection.
for _table in (issued_schedules, agent_task_sources):
    _table.info["initial_install_only"] = True


@event.listens_for(Base.metadata, "before_create")
def _protect_retired_storage(metadata, connection, *, tables, **kwargs):
    """Reject create_all repairs before the first table is created."""
    if issued_schedules not in tables and agent_task_sources not in tables:
        return
    schema = connection.schema_for_object(issued_schedules)
    existing = set(inspect(connection).get_table_names(schema=schema))
    if any(table.schema == issued_schedules.schema and table.name in existing for table in metadata.tables.values()):
        raise RuntimeError("Cannot recreate retired storage in an existing installation")
