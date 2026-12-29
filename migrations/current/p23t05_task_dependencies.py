"""Preserve prerequisites separately from task relationships and run retention."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p23t05_task_dependencies"
down_revision = "0009"
branch_labels = None
depends_on = None

S = settings.DB_SCHEMA


def upgrade():
    op.create_table(
        "task_dependencies",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("tenant_id", sa.Integer, sa.ForeignKey(f"{S}.tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("successor_id", sa.Integer, nullable=False),
        sa.Column("predecessor_id", sa.Integer),
        sa.Column("requires", sa.String(16), nullable=False),
        sa.Column("decision_id", sa.Integer),
        sa.Column("revision", sa.Integer),
        sa.Column("run_id", sa.Integer),
        sa.Column("artifact_id", sa.Integer),
        sa.ForeignKeyConstraint(
            ["tenant_id", "successor_id"], [f"{S}.tasks.tenant_id", f"{S}.tasks.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "predecessor_id"],
            [f"{S}.tasks.tenant_id", f"{S}.tasks.id"],
            ondelete="SET NULL (predecessor_id)",
        ),
        sa.UniqueConstraint("tenant_id", "successor_id", "predecessor_id", name="uq_task_dependency_pair"),
        sa.CheckConstraint("successor_id <> predecessor_id", name="ck_task_dependency_distinct"),
        sa.CheckConstraint(
            "(requires = 'success' AND decision_id IS NULL AND revision IS NULL) OR "
            "(requires IN ('accepted', 'rejected') AND (decision_id IS NULL OR decision_id > 0) AND revision IS NULL) OR "
            "(requires IN ('collected', 'analysis', 'digest') AND decision_id IS NULL)",
            name="ck_task_dependency_requirement",
        ),
        sa.CheckConstraint(
            "(revision IS NULL AND run_id IS NULL AND artifact_id IS NULL) OR "
            "(revision IS NOT NULL AND run_id IS NOT NULL AND artifact_id IS NOT NULL "
            "AND revision > 0 AND run_id > 0 AND artifact_id > 0)",
            name="ck_task_dependency_pin",
        ),
        schema=S,
    )
    op.create_index("ix_task_dependency_predecessor", "task_dependencies", ["tenant_id", "predecessor_id"], schema=S)


def downgrade():
    db = op.get_bind()
    table = db.dialect.identifier_preparer.quote_schema(S) + ".task_dependencies"
    db.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if db.scalar(sa.text(f"SELECT EXISTS(SELECT FROM {table})")):
        raise RuntimeError("task_dependencies_inverse_refused")
    op.drop_table("task_dependencies", schema=S)
