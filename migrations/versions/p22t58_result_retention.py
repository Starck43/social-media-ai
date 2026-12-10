"""Optional workspace result retention overrides; NULL preserves server policy."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t58_result_retention"
down_revision = "0167"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ai_analytics", sa.Column("producer_job_id", sa.Integer(), nullable=True), schema=settings.DB_SCHEMA)
    for name in ("analysis_retention_days", "raw_retention_days"):
        op.add_column("tenants", sa.Column(name, sa.Integer(), nullable=True), schema=settings.DB_SCHEMA)
        op.create_check_constraint(
            f"ck_tenants_{name}", "tenants", f"{name} IS NULL OR {name} BETWEEN 1 AND 3650", schema=settings.DB_SCHEMA
        )


def downgrade():
    bind = op.get_bind()
    s = settings.DB_SCHEMA
    tenants = sa.table("tenants", sa.column("analysis_retention_days"), sa.column("raw_retention_days"), schema=s)
    if bind.execute(
        sa.select(sa.func.count())
        .select_from(tenants)
        .where(sa.or_(tenants.c.analysis_retention_days.is_not(None), tenants.c.raw_retention_days.is_not(None)))
    ).scalar_one():
        raise RuntimeError("Clear workspace retention overrides before downgrade")
    analytics = sa.table("ai_analytics", sa.column("producer_job_id"), schema=s)
    if bind.execute(
        sa.select(sa.func.count()).select_from(analytics).where(analytics.c.producer_job_id.is_not(None))
    ).scalar_one():
        raise RuntimeError("Clear analysis producer attribution before downgrade")
    op.drop_column("ai_analytics", "producer_job_id", schema=s)
    for name in ("raw_retention_days", "analysis_retention_days"):
        op.drop_constraint(f"ck_tenants_{name}", "tenants", type_="check", schema=s)
        op.drop_column("tenants", name, schema=s)
