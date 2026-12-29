"""Store explicit, occurrence-specific consent separately from task drafts and jobs."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p23t09_task_activation"
down_revision = "0010"
branch_labels = None
depends_on = None

S = settings.DB_SCHEMA


def upgrade():
    op.create_table(
        "task_activations",
        sa.Column("tenant_id", sa.Integer, primary_key=True),
        sa.Column("task_id", sa.Integer, primary_key=True),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("task_version", sa.Integer, nullable=False),
        sa.Column("principal_id", sa.Integer, sa.ForeignKey(f"{S}.users.id", ondelete="SET NULL")),
        sa.Column("scheduled", sa.Boolean, nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(64), nullable=False),
        sa.Column("run_id", sa.Integer),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id", "revision"],
            [f"{S}.task_plan_revisions.{name}" for name in ("tenant_id", "task_id", "revision")],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("task_version > 0", name="ck_task_activation_version"),
        sa.CheckConstraint(
            "state IN ('waiting','blocked','paused','skipped','cancelled','admitted')"
            " AND (state = 'admitted') = (run_id IS NOT NULL)",
            name="ck_task_activation_state",
        ),
        schema=S,
    )
    op.create_index(
        "ix_task_activation_pending",
        "task_activations",
        ["tenant_id", "task_id"],
        schema=S,
        postgresql_where=sa.text("state = 'waiting'"),
    )


def downgrade():
    db = op.get_bind()
    table = db.dialect.identifier_preparer.quote_schema(S) + ".task_activations"
    db.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if db.scalar(sa.text(f"SELECT EXISTS(SELECT FROM {table})")):
        raise RuntimeError("task_activations_inverse_refused")
    op.drop_table("task_activations", schema=S)
