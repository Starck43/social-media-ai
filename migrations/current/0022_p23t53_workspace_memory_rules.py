"""Create workspace_memory_rules table for editable team and personal memory (P23-T53)."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "workspace_memory_rules",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.Integer(),
            sa.ForeignKey(f"{settings.DB_SCHEMA}.tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("visibility", sa.String(length=16), nullable=False, server_default="team"),
        sa.Column(
            "owner_user_id",
            sa.Integer(),
            sa.ForeignKey(f"{settings.DB_SCHEMA}.users.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("category", sa.String(length=32), nullable=False, server_default="general"),
        sa.Column("rule_text", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_by_user_id",
            sa.Integer(),
            sa.ForeignKey(f"{settings.DB_SCHEMA}.users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_by_user_id",
            sa.Integer(),
            sa.ForeignKey(f"{settings.DB_SCHEMA}.users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "visibility IN ('team', 'personal')",
            name="ck_workspace_memory_rules_visibility",
        ),
        sa.CheckConstraint(
            "(visibility = 'team' AND owner_user_id IS NULL) OR "
            "(visibility = 'personal' AND owner_user_id IS NOT NULL)",
            name="ck_workspace_memory_rules_owner_scope",
        ),
        sa.CheckConstraint(
            "category IN ('operations', 'communication', 'finance', 'style', 'contacts', 'general')",
            name="ck_workspace_memory_rules_category",
        ),
        schema=settings.DB_SCHEMA,
    )
    op.create_index(
        "ix_workspace_memory_rules_tenant_vis_active",
        "workspace_memory_rules",
        ["tenant_id", "visibility", "is_active"],
        schema=settings.DB_SCHEMA,
    )
    op.create_index(
        "ix_workspace_memory_rules_tenant_owner_vis",
        "workspace_memory_rules",
        ["tenant_id", "owner_user_id", "visibility"],
        schema=settings.DB_SCHEMA,
    )


def downgrade():
    op.drop_index(
        "ix_workspace_memory_rules_tenant_owner_vis",
        table_name="workspace_memory_rules",
        schema=settings.DB_SCHEMA,
    )
    op.drop_index(
        "ix_workspace_memory_rules_tenant_vis_active",
        table_name="workspace_memory_rules",
        schema=settings.DB_SCHEMA,
    )
    op.drop_table("workspace_memory_rules", schema=settings.DB_SCHEMA)
