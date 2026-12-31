"""Seed global service visibility without touching personal grants or login bindings."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p23t35_provider_access"
down_revision = "0018"
branch_labels = None
depends_on = None

S = settings.DB_SCHEMA
DEFAULTS = {
    "google_calendar": True,
    "gmail": True,
    "yandex_calendar": False,
    "jira_cloud": False,
    "slack": False,
    "vk": False,
    "telegram": False,
    "max": False,
    "mailru_mail": False,
    "yandex_mail": False,
    "custom_mail": False,
    "yandex_disk": False,
    "mailru_cloud": False,
    "bitrix24": False,
    "onec": False,
    "local_gateway": False,
}


def upgrade():
    providers = op.create_table(
        "connector_providers",
        sa.Column("provider_id", sa.String(64), primary_key=True),
        sa.Column("superuser_only", sa.Boolean(), nullable=False, server_default=sa.true()),
        schema=S,
    )
    op.bulk_insert(providers, [{"provider_id": key, "superuser_only": value} for key, value in DEFAULTS.items()])


def downgrade():
    providers = sa.Table(
        "connector_providers",
        sa.MetaData(),
        sa.Column("provider_id", sa.String(64)),
        sa.Column("superuser_only", sa.Boolean()),
        schema=S,
    )
    conn = op.get_bind()
    name = conn.dialect.identifier_preparer.format_table(providers)
    op.execute(sa.text(f"LOCK TABLE {name} IN ACCESS EXCLUSIVE MODE"))
    if dict(conn.execute(sa.select(providers)).all()) != DEFAULTS:
        raise RuntimeError("Cannot remove changed connector visibility settings")
    op.drop_table("connector_providers", schema=S)
