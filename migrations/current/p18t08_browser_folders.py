"""Lease and progress for an actor's browser-local folder scan."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p18t08_browser_folders"
down_revision = "0008"
branch_labels = None
depends_on = None

S = settings.DB_SCHEMA


def upgrade():
    op.create_table(
        "browser_folder_runs",
        sa.Column("tenant_id", sa.Integer, sa.ForeignKey(f"{S}.tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey(f"{S}.users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("folder_id", sa.Uuid, primary_key=True),
        sa.Column("task_id", sa.Integer),
        sa.Column("state", sa.String(8), nullable=False),
        sa.Column("processed", sa.Integer, nullable=False),
        sa.Column("incident_id", sa.Uuid, nullable=False),
        sa.Column("lease_hash", sa.String(64)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id"], [f"{S}.tasks.tenant_id", f"{S}.tasks.id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint("processed >= 0", name="ck_browser_folder_count"),
        sa.CheckConstraint(
            "(state = 'running' AND expires_at IS NOT NULL AND lease_hash IS NOT NULL) OR "
            "(state IN ('paused', 'complete') AND expires_at IS NULL AND lease_hash IS NULL)",
            name="ck_browser_folder_state",
        ),
        schema=S,
    )


def downgrade():
    db = op.get_bind()
    table = db.dialect.identifier_preparer.quote_schema(S) + ".browser_folder_runs"
    db.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if db.scalar(sa.text(f"SELECT EXISTS(SELECT FROM {table})")):
        raise RuntimeError("browser_folder_runs_inverse_refused")
    op.drop_table("browser_folder_runs", schema=S)
