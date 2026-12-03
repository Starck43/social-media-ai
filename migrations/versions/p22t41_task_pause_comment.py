"""Add pause timestamp, actor, and encrypted pause comment to canonical tasks.

Additive schema change on ``tasks``; existing rows default to NULL (not paused).
"""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings
from app.models.types.encrypted import EncryptedText

revision = "p22t41_task_pause_comment"
down_revision = "0163"
branch_labels = None
depends_on = None

SCHEMA = settings.DB_SCHEMA


def upgrade() -> None:
    op.add_column("tasks", sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True), schema=SCHEMA)
    op.add_column("tasks", sa.Column("paused_by_user_id", sa.Integer(), nullable=True), schema=SCHEMA)
    op.add_column("tasks", sa.Column("pause_comment_encrypted", EncryptedText(), nullable=True), schema=SCHEMA)
    op.create_foreign_key(
        "fk_tasks_paused_by_user",
        "tasks",
        "users",
        ["paused_by_user_id"],
        ["id"],
        source_schema=SCHEMA,
        referent_schema=SCHEMA,
        ondelete="SET NULL",
    )


def downgrade() -> None:
    bind = op.get_bind()
    quoted = bind.dialect.identifier_preparer.quote_schema(SCHEMA)
    table = f"{quoted}.tasks"
    bind.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
    if bind.scalar(
        sa.text(
            f"SELECT EXISTS (SELECT 1 FROM {table} WHERE paused_at IS NOT NULL "
            "OR paused_by_user_id IS NOT NULL OR pause_comment_encrypted IS NOT NULL)"
        )
    ):
        raise RuntimeError("Downgrade refused: tasks contain durable pause information")
    op.drop_constraint("fk_tasks_paused_by_user", "tasks", schema=SCHEMA, type_="foreignkey")
    op.drop_column("tasks", "pause_comment_encrypted", schema=SCHEMA)
    op.drop_column("tasks", "paused_by_user_id", schema=SCHEMA)
    op.drop_column("tasks", "paused_at", schema=SCHEMA)
