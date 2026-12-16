"""Store a scoped protected digest writer decision; do not enroll existing rows."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t98_protected_digest"
down_revision = "0184"
branch_labels = None
depends_on = None

TABLE = "digest_subscriptions"
COLUMN = "protected_handoff"


def upgrade():
    op.add_column(TABLE, sa.Column(COLUMN, sa.JSON(), nullable=True), schema=settings.DB_SCHEMA)


def downgrade():
    bind = op.get_bind()
    schema = bind.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    table = f"{schema}.{TABLE}"
    bind.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if bind.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE {COLUMN} IS NOT NULL)")):
        raise RuntimeError("Cannot remove a recorded protected digest handoff")
    op.drop_column(TABLE, COLUMN, schema=settings.DB_SCHEMA)
