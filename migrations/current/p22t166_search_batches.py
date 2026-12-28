"""Bounded social search and holder-day usage. No plan grants are seeded."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t166_search_batches"
down_revision = "p22t164_collaborator_rights"
branch_labels = None
depends_on = None


def upgrade():
    schema = settings.DB_SCHEMA
    op.add_column("service_plan_policies", sa.Column("search_policy", sa.JSON()), schema=schema)
    op.add_column("task_plan_revisions", sa.Column("search_options", sa.JSON()), schema=schema)
    op.create_table(
        "search_daily_usage",
        sa.Column("holder_id", sa.Integer(), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("usage", sa.JSON(), nullable=False),
        schema=schema,
    )
    op.create_table(
        "task_search_batches",
        sa.Column("run_id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("principal_id", sa.Integer(), nullable=False),
        sa.Column("parent_id", sa.Integer()),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("cursor_encrypted", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id", "revision"],
            [f"{schema}.task_plan_revisions.{key}" for key in ("tenant_id", "task_id", "revision")],
            ondelete="CASCADE",
        ),
        schema=schema,
    )
    op.create_index(
        "ix_task_search_scope", "task_search_batches", ["tenant_id", "task_id", "revision", "run_id"], schema=schema
    )


def downgrade():
    schema = settings.DB_SCHEMA
    db = op.get_bind()
    prefix = db.dialect.identifier_preparer.quote_schema(schema) + "."
    for name, condition in (
        ("task_search_batches", "true"),
        ("search_daily_usage", "true"),
        ("task_plan_revisions", "search_options IS NOT NULL"),
        ("service_plan_policies", "search_policy IS NOT NULL"),
    ):
        table = prefix + name
        db.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
        if db.scalar(sa.text(f"SELECT EXISTS(SELECT FROM {table} WHERE {condition})")):
            raise RuntimeError("search_batch_inverse_refused")
    op.drop_table("task_search_batches", schema=schema)
    op.drop_table("search_daily_usage", schema=schema)
    op.drop_column("task_plan_revisions", "search_options", schema=schema)
    op.drop_column("service_plan_policies", "search_policy", schema=schema)
