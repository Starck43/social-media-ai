"""Keep existing invitations view-only and refuse to discard explicit grants."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t164_collaborator_rights"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    for field in ("can_run", "can_edit_queries"):
        op.add_column(
            "task_participants",
            sa.Column(field, sa.Boolean(), nullable=False, server_default=sa.false()),
            schema=settings.DB_SCHEMA,
        )


def downgrade():
    schema = settings.DB_SCHEMA
    db = op.get_bind()
    table = db.dialect.identifier_preparer.quote_schema(schema) + ".task_participants"
    db.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if db.scalar(sa.text(f"SELECT EXISTS(SELECT FROM {table} WHERE can_run OR can_edit_queries)")):
        raise RuntimeError("task_collaborator_grants_inverse_refused")
    for field in ("can_edit_queries", "can_run"):
        op.drop_column("task_participants", field, schema=schema)
