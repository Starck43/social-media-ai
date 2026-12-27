"""Thread canonical task notes without retaining deleted parent text."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t160_task_note_threads"
down_revision = "0191"
branch_labels = None
depends_on = None


def upgrade():
    schema = settings.DB_SCHEMA
    op.add_column("task_notes", sa.Column("reply_to_id", sa.Uuid(), nullable=True), schema=schema)
    op.add_column("task_notes", sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True), schema=schema)
    op.create_foreign_key(
        "fk_task_notes_reply_to", "task_notes", "task_notes", ["reply_to_id"], ["id"],
        source_schema=schema, referent_schema=schema, ondelete="SET NULL",
    )
    op.create_index("ix_task_notes_reply_to_id", "task_notes", ["reply_to_id"], schema=schema)


def downgrade():
    bind = op.get_bind()
    schema = settings.DB_SCHEMA
    quoted = bind.dialect.identifier_preparer.quote_schema(schema)
    bind.execute(sa.text(f"LOCK TABLE {quoted}.task_notes IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if bind.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {quoted}.task_notes)")):
        raise RuntimeError("Cannot discard task note thread state while notes exist")
    op.drop_index("ix_task_notes_reply_to_id", table_name="task_notes", schema=schema)
    op.drop_constraint("fk_task_notes_reply_to", "task_notes", type_="foreignkey", schema=schema)
    op.drop_column("task_notes", "updated_at", schema=schema)
    op.drop_column("task_notes", "reply_to_id", schema=schema)
