"""Add task-note replies and optimistic edits to this Alembic lineage."""

from migrations.task_note_threads import downgrade_notes, upgrade_notes

revision = "p22t160_task_note_threads"
down_revision = "0191"
branch_labels = None
depends_on = None


def upgrade():
    upgrade_notes()


def downgrade():
    downgrade_notes()
