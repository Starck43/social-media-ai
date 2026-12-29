"""Persist explicit workspace-profile sharing without modifying private source rows."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "i_p22t183f2_shared_profiles"
down_revision = "i_p22t183f1_contact_audience"
branch_labels = None
depends_on = None

S = settings.DB_SCHEMA


def upgrade():
    op.create_table(
        "shared_contact_profiles",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("tenant_id", sa.Integer, sa.ForeignKey(f"{S}.tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("ref", sa.String(36), unique=True, nullable=False),
        sa.Column("grantor_id", sa.Integer, sa.ForeignKey(f"{S}.users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("connection_id", sa.Integer, nullable=False),
        sa.Column("message_id", sa.Integer, nullable=False),
        sa.Column("contact_id", sa.Integer, nullable=False),
        sa.Column("source_contact_id", sa.Integer, nullable=False),
        sa.Column("peer_key", sa.String(128), nullable=False),
        sa.Column("account_pin", sa.String(64), nullable=False),
        sa.Column("history_pin", sa.String(64), nullable=False),
        sa.Column("evidence_snapshot", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("applied_key", sa.String(128)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ("tenant_id", "contact_id"), (f"{S}.contacts.tenant_id", f"{S}.contacts.id"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ("tenant_id", "source_contact_id"), (f"{S}.contacts.tenant_id", f"{S}.contacts.id"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ("tenant_id", "connection_id"),
            (f"{S}.workspace_connections.tenant_id", f"{S}.workspace_connections.id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("tenant_id", "message_id"),
            (f"{S}.unified_messages.tenant_id", f"{S}.unified_messages.id"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'applied', 'revoked', 'expired', 'stale')", name="ck_shared_contact_profile_state"
        ),
        schema=S,
    )
    op.create_index(
        "uq_shared_profile_live_evidence",
        "shared_contact_profiles",
        ["tenant_id", "connection_id", "peer_key"],
        schema=S,
        unique=True,
        postgresql_where=sa.text("state IN ('pending','applied')"),
    )
    op.create_index("ix_shared_profile_contact", "shared_contact_profiles", ["tenant_id", "contact_id"], schema=S)


def downgrade():
    db = op.get_bind()
    table = db.dialect.identifier_preparer.quote_schema(S) + ".shared_contact_profiles"
    db.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if db.scalar(sa.text(f"SELECT EXISTS(SELECT FROM {table})")):
        raise RuntimeError("shared_contact_profiles_inverse_refused")
    op.drop_table("shared_contact_profiles", schema=S)
