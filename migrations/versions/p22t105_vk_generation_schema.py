"""Prepare nullable VK generation storage without activating any behavior."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t105_vk_generation_schema"
down_revision = "0185"
branch_labels = None
depends_on = None

_TABLE = "user_credentials"
_COLUMN = "vk_search_generation"


def upgrade() -> None:
    # No default, backfill, function or trigger. This is a bounded schema change,
    # not a runtime switch or evidence that a credential was verified.
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.add_column(_TABLE, sa.Column(_COLUMN, sa.Uuid(), nullable=True), schema=settings.DB_SCHEMA)


def downgrade() -> None:
    bind = op.get_bind()
    schema = bind.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    table = f"{schema}.{_TABLE}"
    # Fence the emptiness check against later writers, without waiting.
    op.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT")
    if bind.scalar(sa.text(f"SELECT EXISTS (SELECT FROM {table} WHERE {_COLUMN} IS NOT NULL)")):
        raise RuntimeError("Existing VK credential generations prevent dormant schema downgrade")
    op.drop_column(_TABLE, _COLUMN, schema=settings.DB_SCHEMA)
