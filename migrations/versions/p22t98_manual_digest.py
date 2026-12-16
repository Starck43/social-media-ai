"""Create empty private evidence for an isolated manual digest intent."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t98_manual_digest"
down_revision = "0181"
branch_labels = None
depends_on = None


def upgrade():
    schema = settings.DB_SCHEMA
    op.create_table(
        "digest_manual_intents",
        sa.Column("job_id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("tenant_id", sa.Integer, nullable=False),
        sa.Column("subscription_id", sa.Integer, nullable=False),
        sa.Column("task_id", sa.Integer, nullable=False),
        sa.Column("creator_id", sa.Integer, nullable=False),
        sa.Column("schedule_id", sa.Integer, nullable=False),
        sa.Column("actor_id", sa.Integer, nullable=False),
        sa.Column("payer_user_id", sa.Integer, nullable=False),
        sa.Column("payer_consent_id", sa.Integer, nullable=False),
        sa.Column("payer_consent_version", sa.Integer, nullable=False),
        sa.Column("payer_account_id", sa.Integer, nullable=False),
        sa.Column("epoch", sa.String(32), nullable=False),
        sa.Column("period", sa.String(10), nullable=False),
        sa.Column("timezone_name", sa.String(100), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("authorization", sa.String(64), nullable=False),
        sa.Column("batch_id", sa.Integer),
        sa.ForeignKeyConstraint(
            ["tenant_id", "subscription_id"],
            [f"{schema}.digest_subscriptions.tenant_id", f"{schema}.digest_subscriptions.id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("tenant_id", "subscription_id", name="uq_digest_manual_first_slot"),
        sa.CheckConstraint(
            "actor_id > 0 AND actor_id = creator_id AND payer_user_id = actor_id "
            "AND payer_consent_id > 0 AND payer_consent_version > 0 AND payer_account_id > 0",
            name="ck_digest_manual_authority",
        ),
        schema=schema,
    )


def downgrade():
    bind = op.get_bind()
    schema = bind.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    bind.execute(sa.text(f"LOCK TABLE {schema}.digest_manual_intents IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if bind.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {schema}.digest_manual_intents)")):
        raise RuntimeError("Manual digest evidence requires separately reviewed retention before downgrade")
    op.drop_table("digest_manual_intents", schema=settings.DB_SCHEMA)
