"""Transfer explicitly selected workspace maintenance cursors without losing legacy receipts."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0175"
down_revision = "0174"
branch_labels = None
depends_on = None


def upgrade():
    schema = settings.DB_SCHEMA
    s = op.get_bind().dialect.identifier_preparer.quote_schema(schema)
    op.create_table(
        "maintenance_schedules",
        sa.Column("legacy_id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("tenant_id", sa.Integer, sa.ForeignKey(f"{schema}.tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("definition_hash", sa.String(64), nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_run_at", sa.DateTime(timezone=True)),
        sa.Column("last_job_id", sa.Integer),
        sa.UniqueConstraint("tenant_id", "name", name="uq_maintenance_workspace_name"),
        schema=schema,
    )
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {s}.fence_maintenance_schedule()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_TABLE_NAME = 'agent_tasks' THEN
                IF EXISTS (SELECT FROM {s}.maintenance_schedules WHERE legacy_id = OLD.id)
                    AND EXISTS (SELECT FROM {s}.tenants WHERE id = OLD.tenant_id) THEN
                    RAISE EXCEPTION 'maintenance owns this schedule' USING ERRCODE = '23514';
                END IF;
                IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            ELSIF NEW.agent_task_id IS NOT NULL AND NEW.status IN ('pending', 'running') THEN
                IF EXISTS (SELECT FROM {s}.maintenance_schedules WHERE legacy_id = NEW.agent_task_id) THEN
                    RAISE EXCEPTION 'maintenance owns this schedule' USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
    """
    )
    op.execute(
        f"""
        CREATE TRIGGER maintenance_legacy_fence BEFORE UPDATE OR DELETE ON {s}.agent_tasks
        FOR EACH ROW EXECUTE FUNCTION {s}.fence_maintenance_schedule()
    """
    )
    op.execute(
        f"""
        CREATE TRIGGER maintenance_admission_fence BEFORE INSERT OR UPDATE OF agent_task_id, status ON {s}.jobs
        FOR EACH ROW EXECUTE FUNCTION {s}.fence_maintenance_schedule()
    """
    )


def downgrade():
    s = op.get_bind().dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    bind = op.get_bind()
    op.execute(f"LOCK TABLE {s}.maintenance_schedules IN ACCESS EXCLUSIVE MODE NOWAIT")
    if bind.scalar(sa.text(f"SELECT EXISTS (SELECT FROM {s}.maintenance_schedules)")):
        raise RuntimeError("restore every maintenance schedule before downgrade")
    op.execute(f"DROP TRIGGER maintenance_admission_fence ON {s}.jobs")
    op.execute(f"DROP TRIGGER maintenance_legacy_fence ON {s}.agent_tasks")
    op.execute(f"DROP FUNCTION {s}.fence_maintenance_schedule()")
    op.drop_table("maintenance_schedules", schema=settings.DB_SCHEMA)
