"""Keep scheduled search coverage and provider holds beyond run retention."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    schema = settings.DB_SCHEMA
    op.add_column("task_triggers", sa.Column("search_from", sa.DateTime(timezone=True)), schema=schema)
    op.add_column("task_triggers", sa.Column("search_hold", sa.JSON()), schema=schema)
    op.create_check_constraint(
        "ck_task_trigger_search_hold",
        "task_triggers",
        "search_hold IS NULL OR (NOT enabled AND search_from IS NOT NULL)",
        schema=schema,
    )


def downgrade():
    schema = settings.DB_SCHEMA
    db = op.get_bind()
    table = db.dialect.identifier_preparer.quote_schema(schema) + ".task_triggers"
    db.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if db.scalar(
        sa.text(f"SELECT EXISTS(SELECT FROM {table} WHERE search_hold IS NOT NULL OR search_from IS NOT NULL)")
    ):
        raise RuntimeError("scheduled_search_progress_inverse_refused")
    op.drop_constraint("ck_task_trigger_search_hold", "task_triggers", schema=schema)
    op.drop_column("task_triggers", "search_hold", schema=schema)
    op.drop_column("task_triggers", "search_from", schema=schema)
