"""Allow VK metadata on the existing communication tables."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0174"
down_revision = "p22t75_crm_r2_templates"
branch_labels = None
depends_on = None

_TABLES = ("message_threads", "unified_messages", "contact_channel_stats")
_CHANNELS = "'email', 'telegram', 'max', 'phone', 'bitrix24'"


def _replace(channels: str) -> None:
    for table in _TABLES:
        name = f"ck_{table}_channel"
        op.drop_constraint(name, table, schema=settings.DB_SCHEMA, type_="check")
        op.create_check_constraint(name, table, f"channel IN ({channels})", schema=settings.DB_SCHEMA)


def upgrade() -> None:
    _replace(_CHANNELS + ", 'vk'")


def downgrade() -> None:
    bind = op.get_bind()
    schema = bind.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    for table in _TABLES:
        if bind.scalar(sa.text(f"SELECT EXISTS (SELECT FROM {schema}.{table} WHERE channel='vk')")):
            raise RuntimeError(f"VK metadata remains in {table}")
    _replace(_CHANNELS)
