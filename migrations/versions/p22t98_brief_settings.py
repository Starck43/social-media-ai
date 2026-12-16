"""Stage independent inbox-only brief settings and signed occurrence evidence."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t98_brief_settings"
down_revision = "p22t98_native_digest"
branch_labels = None
depends_on = None

SETTINGS = "morning_brief_settings"
OCCURRENCES = "morning_brief_occurrences"


def upgrade():
    schema = settings.DB_SCHEMA
    op.create_table(
        SETTINGS,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("tenant_id", sa.Integer, sa.ForeignKey(f"{schema}.tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer, sa.ForeignKey(f"{schema}.users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("local_time", sa.String(5), nullable=False),
        sa.Column("timezone_name", sa.String(100), nullable=False),
        sa.Column("days", sa.Integer, nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("inbox_consent", sa.Boolean, nullable=False),
        sa.Column("next_due_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("tenant_id", "user_id", name="uq_brief_settings_recipient"),
        sa.UniqueConstraint("tenant_id", "id", "user_id", name="uq_brief_settings_scope"),
        sa.CheckConstraint("revision > 0 AND days BETWEEN 1 AND 31", name="ck_brief_settings_shape"),
        sa.CheckConstraint(
            "((enabled AND inbox_consent AND next_due_at IS NOT NULL)"
            " OR (NOT enabled AND NOT inbox_consent AND next_due_at IS NULL))",
            name="ck_brief_settings_consent",
        ),
        schema=schema,
    )
    op.create_table(
        OCCURRENCES,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("tenant_id", sa.Integer, nullable=False),
        sa.Column("settings_id", sa.Integer, nullable=False),
        sa.Column("user_id", sa.Integer, nullable=False),
        sa.Column("settings_revision", sa.Integer, nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("local_date", sa.Date, nullable=False),
        sa.Column("intent_token", sa.String(2048), nullable=False),
        sa.Column("job_id", sa.Integer, nullable=False),
        sa.Column("notification_id", sa.Integer),
        sa.ForeignKeyConstraint(
            ["tenant_id", "settings_id", "user_id"],
            [f"{schema}.{SETTINGS}.tenant_id", f"{schema}.{SETTINGS}.id", f"{schema}.{SETTINGS}.user_id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("tenant_id", "user_id", "local_date", name="uq_brief_occurrence_local_date"),
        sa.UniqueConstraint("job_id", name="uq_brief_occurrence_job"),
        schema=schema,
    )


def downgrade():
    bind = op.get_bind()
    schema = bind.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    bind.execute(sa.text(f"LOCK TABLE {schema}.{SETTINGS}, {schema}.{OCCURRENCES} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if bind.scalar(
        sa.text(
            f"SELECT EXISTS (SELECT 1 FROM {schema}.{SETTINGS})" f" OR EXISTS (SELECT 1 FROM {schema}.{OCCURRENCES})"
        )
    ):
        raise RuntimeError("Native brief state requires a separately verified reversal")
    op.drop_table(OCCURRENCES, schema=settings.DB_SCHEMA)
    op.drop_table(SETTINGS, schema=settings.DB_SCHEMA)
