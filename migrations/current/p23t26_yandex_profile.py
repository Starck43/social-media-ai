"""Add optional local account display name and persistent portrait reset preference."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p23t26_yandex_profile"
down_revision = "0017"
branch_labels = None
depends_on = None

S = settings.DB_SCHEMA


def upgrade():
    op.add_column("users", sa.Column("display_name", sa.String(80), nullable=True), schema=S)
    op.add_column(
        "users", sa.Column("avatar_import_blocked", sa.Boolean(), nullable=False, server_default=sa.false()), schema=S
    )


def downgrade():
    users = sa.Table(
        "users",
        sa.MetaData(),
        sa.Column("display_name", sa.String(80)),
        sa.Column("avatar_import_blocked", sa.Boolean()),
        schema=S,
    )
    conn = op.get_bind()
    op.execute(sa.text(f"LOCK TABLE {conn.dialect.identifier_preparer.format_table(users)} IN ACCESS EXCLUSIVE MODE"))
    populated = sa.or_(users.c.display_name.is_not(None), users.c.avatar_import_blocked.is_(True))
    if conn.scalar(sa.select(sa.exists(sa.select(1).select_from(users).where(populated)))):
        raise RuntimeError("Cannot remove account names or avatar reset preferences")
    op.drop_column("users", "avatar_import_blocked", schema=S)
    op.drop_column("users", "display_name", schema=S)
