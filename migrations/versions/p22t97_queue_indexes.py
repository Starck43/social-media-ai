"""Bound recurring maintenance lookups without changing existing rows."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t97_queue_indexes"
down_revision = "0176"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_maintenance_due", "maintenance_schedules", ("tenant_id", "next_run_at", "legacy_id"), "enabled IS TRUE"),
    ("ix_approval_due", "document_approvals", ("tenant_id", "expires_at"), "status = 'pending'"),
    ("ix_outbox_dispatch", "outbox_targets", ("tenant_id", "dispatch_after"), "state = 'approved'"),
    ("ix_outbox_recover", "outbox_targets", ("tenant_id", "claimed_at"), "state = 'claimed'"),
    (
        "ix_commitment_event",
        "notifications",
        ("tenant_id", "related_entity_id"),
        "related_entity_type = 'commitment_reminder'",
    ),
)


def upgrade():
    for name, table, columns, condition in INDEXES:
        op.create_index(name, table, list(columns), schema=settings.DB_SCHEMA, postgresql_where=sa.text(condition))


def downgrade():
    for name, table, _, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table, schema=settings.DB_SCHEMA)
