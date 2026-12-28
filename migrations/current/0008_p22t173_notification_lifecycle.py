"""Personal incident state, minimal replay evidence and the global cleanup cursor."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

S = settings.DB_SCHEMA


def upgrade():
    op.add_column("notifications", sa.Column("occurrences", sa.Integer, nullable=False, server_default="1"), schema=S)
    op.add_column("notifications", sa.Column("resolved_at", sa.DateTime(timezone=True)), schema=S)
    op.create_index(
        "ix_notifications_incident",
        "notifications",
        ["tenant_id", "related_entity_type", "related_entity_id"],
        schema=S,
    )
    op.create_table(
        "notification_replays",
        sa.Column("tenant_id", sa.Integer, sa.ForeignKey(f"{S}.tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("dedup_key", sa.String(200), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("event_id", sa.Integer, nullable=False),
        schema=S,
    )
    op.create_table(
        "notification_cleanup",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        schema=S,
    )


def downgrade():
    db = op.get_bind()
    prefix = db.dialect.identifier_preparer.quote_schema(S) + "."
    db.execute(
        sa.text(
            f"LOCK TABLE {prefix}notifications, {prefix}notification_replays, {prefix}notification_cleanup IN ACCESS EXCLUSIVE MODE NOWAIT"
        )
    )
    if db.scalar(
        sa.text(
            f"SELECT EXISTS(SELECT FROM {prefix}notification_replays) OR EXISTS(SELECT FROM {prefix}notifications WHERE resolved_at IS NOT NULL OR occurrences <> 1) OR EXISTS(SELECT FROM {prefix}notification_cleanup)"
        )
    ):
        raise RuntimeError("notification_lifecycle_inverse_refused")
    op.drop_table("notification_cleanup", schema=S)
    op.drop_table("notification_replays", schema=S)
    op.drop_index("ix_notifications_incident", table_name="notifications", schema=S)
    op.drop_column("notifications", "resolved_at", schema=S)
    op.drop_column("notifications", "occurrences", schema=S)
