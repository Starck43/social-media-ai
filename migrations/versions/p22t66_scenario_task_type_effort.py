"""Add task_type and thinking_effort columns to agent_scenarios.

Revision ID: p22t66_scenario_task_type_effort
Revises: p22t28_disk_folder_binding
Create Date: 2026-12-11
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision: str = "p22t66_scenario_task_type_effort"
down_revision: Union[str, Sequence[str], None] = "p22t28_disk_folder_binding"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    s = settings.DB_SCHEMA
    op.add_column(
        "agent_scenarios",
        sa.Column("task_type", sa.String(length=32), nullable=False, server_default="social"),
        schema=s,
    )
    op.add_column(
        "agent_scenarios",
        sa.Column("thinking_effort", sa.String(length=16), nullable=False, server_default="medium"),
        schema=s,
    )
    op.create_check_constraint(
        "ck_agent_scenarios_task_type",
        "agent_scenarios",
        "task_type IN ('social', 'mail', 'documents', 'general')",
        schema=s,
    )
    op.create_check_constraint(
        "ck_agent_scenarios_thinking_effort",
        "agent_scenarios",
        "thinking_effort IN ('low', 'medium', 'high')",
        schema=s,
    )
    op.create_index(
        "ix_agent_scenarios_tenant_task_type",
        "agent_scenarios",
        ["tenant_id", "task_type"],
        schema=s,
    )


def downgrade() -> None:
    s = settings.DB_SCHEMA
    op.drop_index("ix_agent_scenarios_tenant_task_type", table_name="agent_scenarios", schema=s)
    op.drop_constraint("ck_agent_scenarios_thinking_effort", "agent_scenarios", schema=s, type_="check")
    op.drop_constraint("ck_agent_scenarios_task_type", "agent_scenarios", schema=s, type_="check")
    op.drop_column("agent_scenarios", "thinking_effort", schema=s)
    op.drop_column("agent_scenarios", "task_type", schema=s)
