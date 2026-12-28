"""Add encrypted attachment metadata table for task notes (5 MB total per note)."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    schema = settings.DB_SCHEMA
    op.create_table(
        "task_note_attachments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column(
            "note_id",
            sa.Uuid(),
            sa.ForeignKey(f"{schema}.task_notes.id", name="fk_task_note_attachments_note", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("filename_encrypted", sa.String(), nullable=False),
        sa.Column("content_type", sa.String(128), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.clock_timestamp()),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id"],
            [f"{schema}.tasks.tenant_id", f"{schema}.tasks.id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("size_bytes > 0 AND size_bytes <= 5242880", name="ck_task_note_attachments_size"),
        sa.CheckConstraint("char_length(sha256) = 64", name="ck_task_note_attachments_sha256"),
        schema=schema,
    )
    op.create_index(
        "ix_task_note_attachments_note",
        "task_note_attachments",
        ["tenant_id", "task_id", "note_id", "created_at", "id"],
        schema=schema,
    )


def downgrade():
    schema = settings.DB_SCHEMA
    db = op.get_bind()
    prefix = db.dialect.identifier_preparer.quote_schema(schema) + "."
    table = prefix + "task_note_attachments"
    db.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if db.scalar(sa.text(f"SELECT EXISTS(SELECT FROM {table})")):
        raise RuntimeError("task_note_attachments_inverse_refused")
    op.drop_index("ix_task_note_attachments_note", table_name="task_note_attachments", schema=schema)
    op.drop_table("task_note_attachments", schema=schema)
