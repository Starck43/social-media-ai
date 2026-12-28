"""Keep existing invitations view-only and refuse to discard explicit grants."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def _dispatch_guard(*, delegated):
    """Amend only the payer equality clause, preserving all existing guards."""
    db = op.get_bind()
    schema = db.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    definition = db.scalar(
        sa.text("SELECT pg_get_functiondef(to_regprocedure(:name))"),
        {"name": f"{schema}.check_personal_llm_dispatch_account()"},
    )
    same_user = "NEW.initiated_by_user_id IS DISTINCT FROM NEW.payer_user_id"
    exception = f"""{same_user} AND NOT EXISTS (
        SELECT 1 FROM {schema}.jobs j
        JOIN {schema}.task_runs r ON r.tenant_id = j.tenant_id AND r.job_id = j.id AND r.id = j.task_run_id
        JOIN {schema}.tasks t ON t.tenant_id = r.tenant_id AND t.id = r.task_id
        JOIN {schema}.task_participants p ON p.tenant_id = t.tenant_id AND p.task_id = t.id
        JOIN {schema}.tenant_users m ON m.tenant_id = t.tenant_id AND m.user_id = p.user_id
        JOIN {schema}.llm_dispatch_receipts d ON d.tenant_id = j.tenant_id AND d.job_id = j.id
        WHERE j.id = NEW.job_id AND j.tenant_id = NEW.tenant_id
          AND d.dispatch_id = NEW.dispatch_id AND d.purpose = NEW.purpose AND d.stage = NEW.stage
          AND NEW.purpose <> 'admin_probe' AND NEW.agent_session_id IS NULL
          AND j.job_type = 'task.execute' AND j.status = 'running' AND r.status = 'running'
          AND j.initiated_by_user_id = NEW.initiated_by_user_id AND r.principal_id = NEW.initiated_by_user_id
          AND r.payer_user_id = NEW.payer_user_id AND t.owner_user_id = NEW.payer_user_id
          AND t.visibility <> 'private' AND t.deleted_at IS NULL AND t.status NOT IN ('done', 'cancelled')
          AND p.user_id = NEW.initiated_by_user_id AND p.role = 'collaborator' AND p.can_run
          AND m.is_active AND m.channel = 'web'
    )"""
    before, after = (same_user, exception) if delegated else (exception, same_user)
    if not definition or definition.count(before + " THEN") != 1:
        raise RuntimeError("personal_dispatch_guard_changed")
    db.exec_driver_sql(definition.replace(before + " THEN", after + " THEN"))


def upgrade():
    for field in ("can_run", "can_edit_queries"):
        op.add_column(
            "task_participants",
            sa.Column(field, sa.Boolean(), nullable=False, server_default=sa.false()),
            schema=settings.DB_SCHEMA,
        )
    _dispatch_guard(delegated=True)


def downgrade():
    schema = settings.DB_SCHEMA
    db = op.get_bind()
    table = db.dialect.identifier_preparer.quote_schema(schema) + ".task_participants"
    db.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if db.scalar(sa.text(f"SELECT EXISTS(SELECT FROM {table} WHERE can_run OR can_edit_queries)")):
        raise RuntimeError("task_collaborator_grants_inverse_refused")
    _dispatch_guard(delegated=False)
    for field in ("can_edit_queries", "can_run"):
        op.drop_column("task_participants", field, schema=schema)
