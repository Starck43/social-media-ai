"""Allow the `crm` task type in agent_scenarios and scenario_templates CHECK constraints.

Revision ID: p22t75_crm_task_type
Revises: 0173
Create Date: 2026-12-13
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision: str = "p22t75_crm_task_type"
down_revision: Union[str, Sequence[str], None] = "0173"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = (
    ("agent_scenarios", "ck_agent_scenarios_task_type"),
    ("scenario_templates", "ck_scenario_templates_task_type"),
)
_OLD = "task_type IN ('social', 'mail', 'documents', 'general')"
_NEW = "task_type IN ('social', 'mail', 'documents', 'general', 'crm')"


def _replace(table: str, name: str, expression: str) -> None:
    s = settings.DB_SCHEMA
    op.drop_constraint(name, table, schema=s, type_="check")
    op.create_check_constraint(name, table, expression, schema=s)


def upgrade() -> None:
    for table, name in _TABLES:
        _replace(table, name, _NEW)


def downgrade() -> None:
    s = settings.DB_SCHEMA
    bind = op.get_bind()
    for table, _name in _TABLES:
        count = bind.execute(
            sa.text(f'SELECT count(*) FROM "{s}"."{table}" WHERE task_type = :t'), {"t": "crm"}
        ).scalar()
        if count:
            raise RuntimeError(f"Refusing downgrade: {count} {table} rows use task_type='crm'")
    for table, name in _TABLES:
        _replace(table, name, _OLD)
