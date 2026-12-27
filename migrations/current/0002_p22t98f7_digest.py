"""Canonical subscription admission and bounded delivery proof."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    schema = settings.DB_SCHEMA
    # T101's validated CHECK schedule_id IS NULL remains in place.
    op.alter_column("digest_subscriptions", "schedule_id", nullable=True, schema=schema)
    op.add_column("digest_subscription_batches", sa.Column("delivery_job_id", sa.Integer), schema=schema)
    op.create_unique_constraint(
        "uq_digest_batch_delivery_job", "digest_subscription_batches", ["delivery_job_id"], schema=schema
    )
    op.create_table(
        "digest_delivery_receipts",
        sa.Column("job_id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("tenant_id", sa.Integer, sa.ForeignKey(f"{schema}.tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("subscription_id", sa.Integer, nullable=False),
        sa.Column("task_id", sa.Integer, nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), index=True),
        sa.Index(
            "uq_digest_delivery_due",
            "tenant_id",
            "subscription_id",
            "due_at",
            unique=True,
            postgresql_where=sa.text("state <> 'cancelled'"),
        ),
        schema=schema,
    )


def downgrade():
    schema = settings.DB_SCHEMA
    db = op.get_bind()
    s = db.dialect.identifier_preparer.quote_schema(schema)
    db.execute(
        sa.text(
            f"LOCK TABLE {s}.digest_subscriptions, {s}.jobs, {s}.digest_delivery_receipts IN ACCESS EXCLUSIVE MODE NOWAIT"
        )
    )
    if db.scalar(
        sa.text(
            f"SELECT EXISTS(SELECT FROM {s}.digest_subscriptions) OR EXISTS(SELECT FROM {s}.digest_delivery_receipts)"
            f" OR EXISTS(SELECT FROM {s}.jobs WHERE job_type='digest.canonical')"
        )
    ):
        raise RuntimeError("populated_digest_delivery_inverse_refused")
    op.drop_table("digest_delivery_receipts", schema=schema)
    op.drop_column("digest_subscription_batches", "delivery_job_id", schema=schema)
    op.alter_column("digest_subscriptions", "schedule_id", nullable=False, schema=schema)
