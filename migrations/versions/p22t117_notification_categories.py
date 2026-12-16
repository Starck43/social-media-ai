"""Add per-category presentation choices without rewriting existing preferences."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from app.core.config import settings

revision = "p22t117_notification_categories"
down_revision = "0181"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "notification_preferences", sa.Column("categories", JSONB(none_as_null=True)), schema=settings.DB_SCHEMA
    )


def downgrade():
    schema = settings.DB_SCHEMA
    connection = op.get_bind()
    table = f"{connection.dialect.identifier_preparer.quote_schema(schema)}.notification_preferences"
    connection.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
    if connection.scalar(sa.text(f"SELECT EXISTS (SELECT FROM {table} WHERE categories IS NOT NULL OR version > 1)")):
        raise RuntimeError("Cannot remove saved notification category choices")
    op.drop_column("notification_preferences", "categories", schema=schema)
