"""Add optional user portrait/avatar storage columns to users (P23-T18)."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

S = settings.DB_SCHEMA


def upgrade():
    op.add_column("users", sa.Column("avatar_data", sa.LargeBinary(), nullable=True), schema=S)
    op.add_column("users", sa.Column("avatar_content_type", sa.String(length=64), nullable=True), schema=S)
    op.add_column("users", sa.Column("avatar_etag", sa.String(length=32), nullable=True), schema=S)


def downgrade():
    op.drop_column("users", "avatar_etag", schema=S)
    op.drop_column("users", "avatar_content_type", schema=S)
    op.drop_column("users", "avatar_data", schema=S)
