"""Stage a private subscription cursor and its scoped admission receipt. No data backfill."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t98_native_digest"
down_revision = "0178"
branch_labels = None
depends_on = None

SUBSCRIPTIONS = "digest_subscriptions"
OCCURRENCES = "digest_subscription_occurrences"
CURSOR = (
    "(native_epoch IS NULL AND native_due_at IS NULL AND native_timezone IS NULL AND native_last_job_id IS NULL)"
    " OR (native_epoch IS NOT NULL AND native_due_at IS NOT NULL AND native_timezone IS NOT NULL)"
)


def upgrade():
    schema = settings.DB_SCHEMA
    for column in (
        sa.Column("native_epoch", sa.String(32)),
        sa.Column("native_due_at", sa.DateTime(timezone=True)),
        sa.Column("native_timezone", sa.String(100)),
        sa.Column("native_last_job_id", sa.Integer),
    ):
        op.add_column(SUBSCRIPTIONS, column, schema=schema)
    op.create_check_constraint("ck_digest_subscription_native_cursor", SUBSCRIPTIONS, CURSOR, schema=schema)
    op.create_table(
        OCCURRENCES,
        sa.Column("job_id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("tenant_id", sa.Integer, nullable=False),
        sa.Column("subscription_id", sa.Integer, nullable=False),
        sa.Column("task_id", sa.Integer, nullable=False),
        sa.Column("creator_id", sa.Integer, nullable=False),
        sa.Column("schedule_id", sa.Integer, nullable=False),
        sa.Column("epoch", sa.String(32), nullable=False),
        sa.Column("period", sa.String(10), nullable=False),
        sa.Column("timezone_name", sa.String(100), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("batch_id", sa.Integer),
        sa.ForeignKeyConstraint(
            ["tenant_id", "subscription_id"],
            [f"{schema}.{SUBSCRIPTIONS}.tenant_id", f"{schema}.{SUBSCRIPTIONS}.id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("tenant_id", "subscription_id", "due_at", name="uq_digest_subscription_occurrence"),
        schema=schema,
    )


def downgrade():
    bind = op.get_bind()
    schema = bind.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    bind.execute(
        sa.text(f"LOCK TABLE {schema}.{SUBSCRIPTIONS}, {schema}.{OCCURRENCES} IN ACCESS EXCLUSIVE MODE NOWAIT")
    )
    used = bind.scalar(
        sa.text(
            f"SELECT EXISTS (SELECT 1 FROM {schema}.{SUBSCRIPTIONS} WHERE native_epoch IS NOT NULL)"
            f" OR EXISTS (SELECT 1 FROM {schema}.{OCCURRENCES})"
        )
    )
    if used:
        raise RuntimeError("Native digest history requires confirmed reversal before downgrade")
    op.drop_table(OCCURRENCES, schema=settings.DB_SCHEMA)
    op.drop_constraint("ck_digest_subscription_native_cursor", SUBSCRIPTIONS, schema=settings.DB_SCHEMA)
    for column in ("native_last_job_id", "native_timezone", "native_due_at", "native_epoch"):
        op.drop_column(SUBSCRIPTIONS, column, schema=settings.DB_SCHEMA)
