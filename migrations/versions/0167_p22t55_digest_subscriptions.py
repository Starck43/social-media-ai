"""Per-task digest subscriptions. 0167 explicitly reserved by the owner."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0167"
down_revision = "0166"
branch_labels = None
depends_on = None


def timestamps():
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]


def upgrade():
    s = settings.DB_SCHEMA
    op.create_table(
        "digest_subscriptions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("tenant_id", sa.Integer, sa.ForeignKey(f"{s}.tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task_id", sa.Integer, nullable=False),
        sa.Column(
            "schedule_id", sa.Integer, sa.ForeignKey(f"{s}.agent_tasks.id", ondelete="NO ACTION"), nullable=False
        ),
        sa.Column("creator_id", sa.Integer, sa.ForeignKey(f"{s}.users.id", ondelete="SET NULL")),
        sa.Column("period", sa.String(10), nullable=False),
        sa.Column("is_active", sa.Boolean, nullable=False),
        sa.Column("last_sent_at", sa.DateTime(timezone=True)),
        sa.Column("last_analysis_id", sa.Integer),
        sa.Column("last_error", sa.Text),
        *timestamps(),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id"], [f"{s}.tasks.tenant_id", f"{s}.tasks.id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint("tenant_id", "task_id", name="uq_digest_subscription_task"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_digest_subscription_scope"),
        sa.UniqueConstraint("schedule_id", name="uq_digest_subscription_schedule"),
        sa.CheckConstraint("period IN ('day','week','month')", name="ck_digest_subscription_period"),
        schema=s,
    )
    op.create_table(
        "digest_subscription_batches",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("tenant_id", sa.Integer, sa.ForeignKey(f"{s}.tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("subscription_id", sa.Integer, nullable=False),
        sa.Column("period_start", sa.Date, nullable=False),
        sa.Column("period_end", sa.Date, nullable=False),
        sa.Column("analysis_ids", sa.JSON, nullable=False),
        sa.Column("run_id", sa.Integer, sa.ForeignKey(f"{s}.digest_runs.id", ondelete="NO ACTION")),
        sa.Column("generation", sa.String(32)),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("error", sa.Text),
        *timestamps(),
        sa.ForeignKeyConstraint(
            ["tenant_id", "subscription_id"],
            [f"{s}.digest_subscriptions.tenant_id", f"{s}.digest_subscriptions.id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("subscription_id", "period_start", "period_end", name="uq_digest_subscription_window"),
        schema=s,
    )


def downgrade():
    schema = settings.DB_SCHEMA
    bind = op.get_bind()
    count = bind.execute(sa.text(f'SELECT count(*) FROM "{schema}".digest_subscriptions')).scalar_one()
    if count:
        raise RuntimeError("Cannot downgrade digest subscriptions with retained history")
    op.drop_table("digest_subscription_batches", schema=schema)
    op.drop_table("digest_subscriptions", schema=schema)
