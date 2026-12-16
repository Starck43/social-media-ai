"""Add internal immutable procurement comparison snapshots."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from app.core.config import settings

revision = "p22t94f2_case_comparisons"
down_revision = "0181"
branch_labels = None
depends_on = None
TABLE = "case_comparison_revisions"


def upgrade():
    schema = settings.DB_SCHEMA
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey(f"{schema}.tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("case_evidence_id", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey(f"{schema}.users.id", ondelete="SET NULL")),
        sa.Column("sku", sa.String(120), nullable=False),
        sa.Column("snapshot_hash", sa.String(71), nullable=False),
        sa.Column("snapshot", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["tenant_id", "case_evidence_id"],
            [f"{schema}.knowledge_snippets.tenant_id", f"{schema}.knowledge_snippets.id"],
            name="fk_case_comparison_evidence",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("tenant_id", "case_evidence_id", "snapshot_hash", name="uq_case_comparison_snapshot"),
        sa.CheckConstraint("snapshot_hash ~ '^sha256:[0-9a-f]{64}$'", name="ck_case_comparison_hash"),
        sa.CheckConstraint("jsonb_typeof(snapshot) = 'object'", name="ck_case_comparison_snapshot_object"),
        schema=schema,
    )
    op.create_index("ix_case_comparison_latest", TABLE, ["tenant_id", "case_evidence_id", "sku", "id"], schema=schema)


def downgrade():
    connection = op.get_bind()
    schema = settings.DB_SCHEMA
    # Serialize the empty check with writes before removing the table.
    qualified = f"{connection.dialect.identifier_preparer.quote_schema(schema)}.{TABLE}"
    connection.execute(sa.text(f"LOCK TABLE {qualified} IN ACCESS EXCLUSIVE MODE"))
    if connection.execute(sa.text(f"SELECT EXISTS (SELECT 1 FROM {qualified})")).scalar_one():
        raise RuntimeError("Cannot drop populated Cases comparison history.")
    op.drop_table(TABLE, schema=schema)
