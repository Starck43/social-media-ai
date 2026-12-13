"""Declared OpenAI-compatible effort levels and explicit workspace selection."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0173"
down_revision = "0172"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("llm_models", sa.Column("reasoning_efforts", sa.String(96)), schema=settings.DB_SCHEMA)
    op.add_column("tenants", sa.Column("agent_reasoning_effort", sa.String(16)), schema=settings.DB_SCHEMA)


def downgrade():
    op.drop_column("tenants", "agent_reasoning_effort", schema=settings.DB_SCHEMA)
    op.drop_column("llm_models", "reasoning_efforts", schema=settings.DB_SCHEMA)
