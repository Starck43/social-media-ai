"""Workspace sender standing and tenant-preserving contact deletion."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0172"
down_revision = "0171"
branch_labels = None
depends_on = None


def _contact_keys(action):
    schema = settings.DB_SCHEMA
    for table in ("message_threads", "unified_messages", "crm_entities"):
        name = f"fk_{table}_contact"
        op.drop_constraint(name, table, schema=schema, type_="foreignkey")
        op.create_foreign_key(
            name,
            table,
            "contacts",
            ["tenant_id", "contact_id"],
            ["tenant_id", "id"],
            source_schema=schema,
            referent_schema=schema,
            ondelete=action,
        )


def upgrade():
    schema = settings.DB_SCHEMA
    op.add_column(
        "contacts", sa.Column("standing", sa.String(16), nullable=False, server_default="normal"), schema=schema
    )
    op.create_check_constraint(
        "ck_contact_standing", "contacts", "standing IN ('normal','low','important')", schema=schema
    )
    _contact_keys("SET NULL (contact_id)")


def downgrade():
    _contact_keys("SET NULL")
    op.drop_column("contacts", "standing", schema=settings.DB_SCHEMA)
