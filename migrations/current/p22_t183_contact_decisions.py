"""Create durable, initiator-scoped local contact decisions."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "i_p22t183_contact_decisions"
down_revision = "0011"
branch_labels = None
depends_on = None

S = settings.DB_SCHEMA


def upgrade():
    op.create_table(
        "contact_merge_decisions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("tenant_id", sa.Integer, sa.ForeignKey(f"{S}.tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_id", sa.Integer, sa.ForeignKey(f"{S}.users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_contact_id", sa.Integer, nullable=False),
        sa.Column("target_contact_id", sa.Integer, nullable=False),
        sa.Column("snapshot", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        *(
            sa.ForeignKeyConstraint(
                ("tenant_id", f"{side}_contact_id"), (f"{S}.contacts.tenant_id", f"{S}.contacts.id"), ondelete="CASCADE"
            )
            for side in ("source", "target")
        ),
        sa.CheckConstraint("source_contact_id != target_contact_id", name="ck_contact_decision_distinct"),
        sa.CheckConstraint(
            "state IN ('pending', 'approved', 'rejected', 'stale')", name="ck_contact_decision_state"
        ),
        schema=S,
    )
    op.create_index(
        "ix_contact_decision_actor", "contact_merge_decisions", ("tenant_id", "actor_id", "state", "id"), schema=S
    )


def downgrade():
    db = op.get_bind()
    table = db.dialect.identifier_preparer.quote_schema(S) + ".contact_merge_decisions"
    db.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if db.scalar(sa.text(f"SELECT EXISTS(SELECT FROM {table})")):
        raise RuntimeError("contact_decisions_inverse_refused")
    op.drop_table("contact_merge_decisions", schema=S)
