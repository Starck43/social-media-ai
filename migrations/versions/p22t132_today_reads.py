"""P22-T132: private per-actor/per-visible-run read markers; no historical backfill."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t132_today_reads"
down_revision = "0187"
branch_labels = None
depends_on = None

TABLE = "today_result_reads"
TASK_STATE = "today_task_dispositions"


def upgrade():
    schema = settings.DB_SCHEMA
    op.create_table(
        TABLE,
        sa.Column("tenant_id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey(f"{schema}.users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("run_id", sa.Integer(), primary_key=True),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["tenant_id", "run_id"],
            [f"{schema}.task_runs.tenant_id", f"{schema}.task_runs.id"],
            ondelete="CASCADE",
        ),
        schema=schema,
    )
    op.create_table(
        TASK_STATE,
        sa.Column("tenant_id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey(f"{schema}.users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("task_id", sa.Integer(), primary_key=True),
        sa.Column("snoozed_until", sa.DateTime(timezone=True)),
        sa.Column("dismissed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("seen_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id"],
            [f"{schema}.tasks.tenant_id", f"{schema}.tasks.id"],
            ondelete="CASCADE",
        ),
        schema=schema,
    )


def downgrade():
    bind = op.get_bind()
    schema = bind.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    names = [f"{schema}.{name}" for name in (TABLE, TASK_STATE)]
    bind.execute(sa.text(f"LOCK TABLE {', '.join(names)} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if any(bind.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {name})")) for name in names):
        raise RuntimeError("Cannot discard saved personal dashboard state")
    op.drop_table(TASK_STATE, schema=settings.DB_SCHEMA)
    op.drop_table(TABLE, schema=settings.DB_SCHEMA)
