"""Private canonical effect receipt; no automatic enrollment or grants."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t99_effect_receipt"
down_revision = "0185"
branch_labels = None
depends_on = None

TABLE = "task_effect_receipts"
STATES = (
    "(state = 'reserved' AND started_at IS NULL AND settled_at IS NULL)"
    " OR (state = 'started' AND started_at IS NOT NULL AND settled_at IS NULL)"
    " OR (state = 'settled' AND started_at IS NOT NULL AND settled_at IS NOT NULL)"
)


def upgrade():
    schema = settings.DB_SCHEMA
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey(f"{schema}.tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("principal_id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("claim_attempt", sa.Integer(), nullable=False),
        sa.Column("claim_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("step_name", sa.String(64), nullable=False),
        sa.Column("effect_key", sa.String(64), nullable=False),
        sa.Column("intent_digest", sa.String(64), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("tenant_id", "effect_key", name="uq_task_effect_receipt_key"),
        sa.CheckConstraint(STATES, name="ck_task_effect_receipt_state"),
        schema=schema,
    )
    op.create_index("ix_task_effect_receipt_task_time", TABLE, ["tenant_id", "task_id", "reserved_at"], schema=schema)


def downgrade():
    bind = op.get_bind()
    schema = bind.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    table = f"{schema}.{TABLE}"
    bind.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if bind.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table})")):
        raise RuntimeError("Cannot remove a recorded native rehearsal receipt")
    op.drop_table(TABLE, schema=settings.DB_SCHEMA)
