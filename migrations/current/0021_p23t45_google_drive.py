"""Register Google Drive separately from Google sign-in, Gmail and Calendar."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

DEFAULTS = {"google_drive": True}
providers = sa.table(
    "connector_providers",
    sa.column("provider_id", sa.String),
    sa.column("superuser_only", sa.Boolean),
    schema=settings.DB_SCHEMA,
)


def upgrade():
    op.bulk_insert(providers, [{"provider_id": key, "superuser_only": value} for key, value in DEFAULTS.items()])


def downgrade():
    conn = op.get_bind()
    grants = sa.table("workspace_connections", sa.column("provider_id", sa.String), schema=settings.DB_SCHEMA)
    name = conn.dialect.identifier_preparer.format_table(grants)
    op.execute(sa.text(f"LOCK TABLE {name} IN SHARE MODE"))
    if conn.scalar(sa.select(sa.exists().where(grants.c.provider_id == "google_drive"))):
        raise RuntimeError("Google Drive connection history must be preserved")
    result = conn.execute(
        providers.delete().where(providers.c.provider_id == "google_drive", providers.c.superuser_only.is_(True))
    )
    if result.rowcount != 1:
        raise RuntimeError("Google Drive visibility differs from its default")
