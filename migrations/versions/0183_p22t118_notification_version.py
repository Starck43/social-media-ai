"""Allow both supported preference formats on baseline and metadata-built schemas."""

from alembic import op
from sqlalchemy import text

from app.core.config import settings

revision = "0183"
down_revision = "0182"
branch_labels = None
depends_on = None

CHECK = "ck_notification_preferences_version"


def _replace(*, legacy: bool):
    db = op.get_bind()
    schema = db.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    table = f"{schema}.notification_preferences"
    db.execute(text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
    if legacy and db.scalar(text(f"SELECT EXISTS (SELECT FROM {table} WHERE version <> 1 OR categories IS NOT NULL)")):
        raise RuntimeError("Cannot downgrade saved notification categories to version 1")
    # The baseline carried the v1 check. Old metadata-created schemas omitted it.
    db.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {CHECK}"))
    op.create_check_constraint(
        CHECK, "notification_preferences", "version = 1" if legacy else "version IN (1, 2)", schema=settings.DB_SCHEMA
    )


def upgrade():
    _replace(legacy=False)


def downgrade():
    _replace(legacy=True)
