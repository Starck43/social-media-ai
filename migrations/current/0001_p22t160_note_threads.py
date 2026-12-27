"""Add task-note replies and optimistic edits to this Alembic lineage."""

from migrations.task_note_threads import downgrade_notes, upgrade_notes

revision = "0001"
down_revision = "baseline_0191"
branch_labels = None
depends_on = None


def upgrade():
    upgrade_notes()


def downgrade():
    downgrade_notes()
