"""Encrypted personal and team notes on canonical tasks."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t154_task_notes"
down_revision = "0189"
branch_labels = None
depends_on = None


def upgrade():
    schema = settings.DB_SCHEMA
    op.create_table(
        "task_notes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("author_id", sa.Integer(), sa.ForeignKey(f"{schema}.users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("team", sa.Boolean(), nullable=False),
        sa.Column("body_encrypted", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.clock_timestamp()),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id"], [f"{schema}.tasks.tenant_id", f"{schema}.tasks.id"], ondelete="CASCADE"
        ),
        schema=schema,
    )
    op.create_index("ix_task_notes_history", "task_notes", ["tenant_id", "task_id", "created_at", "id"], schema=schema)


def downgrade():
    bind = op.get_bind()
    schema = bind.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    bind.execute(sa.text(f"LOCK TABLE {schema}.task_notes IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if bind.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {schema}.task_notes)")):
        raise RuntimeError("Cannot discard saved task notes")
    op.drop_table("task_notes", schema=settings.DB_SCHEMA)
