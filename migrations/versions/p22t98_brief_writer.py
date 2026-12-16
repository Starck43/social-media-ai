"""Create an empty, independent, durable morning-brief writer selection."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t98_brief_writer"
down_revision = "p22t98_brief_settings"
branch_labels = None
depends_on = None

TABLE = "morning_brief_writers"
GUARD = "protect_brief_writer_history"


def upgrade():
    schema = settings.DB_SCHEMA
    quote = op.get_bind().dialect.identifier_preparer.quote_schema
    s = quote(schema)
    op.create_table(
        TABLE,
        sa.Column("tenant_id", sa.Integer, sa.ForeignKey(f"{schema}.tenants.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.Integer, primary_key=True),
        sa.Column("alias_id", sa.Integer, nullable=False),
        sa.Column("settings_id", sa.Integer, nullable=False),
        sa.Column("settings_revision", sa.Integer, nullable=False),
        sa.Column("definition_hash", sa.String(64), nullable=False),
        sa.Column("original_due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("legacy_predecessor_job_id", sa.Integer),
        sa.Column("writer", sa.String(8), nullable=False),
        sa.Column("generation", sa.Integer, nullable=False),
        sa.Column("next_due_at", sa.DateTime(timezone=True)),
        sa.Column("claim_job_id", sa.Integer),
        sa.Column("claim_generation", sa.Integer),
        sa.UniqueConstraint("tenant_id", "alias_id", name="uq_brief_writer_alias"),
        sa.UniqueConstraint("tenant_id", "settings_id", name="uq_brief_writer_settings"),
        sa.CheckConstraint("writer IN ('legacy','native','hold') AND generation > 0", name="ck_brief_writer_owner"),
        sa.CheckConstraint(
            "(writer = 'hold' AND next_due_at IS NULL AND claim_job_id IS NULL AND claim_generation IS NULL)"
            " OR (writer <> 'hold' AND next_due_at IS NOT NULL AND"
            " ((claim_job_id IS NULL AND claim_generation IS NULL)"
            " OR (claim_job_id IS NOT NULL AND claim_job_id > 0 AND claim_generation IS NOT NULL AND claim_generation = generation)))",
            name="ck_brief_writer_cursor",
        ),
        schema=schema,
    )
    op.execute(
        sa.text(
            f"""
        CREATE FUNCTION {s}.{GUARD}() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        DECLARE
          expected_generation integer;
        BEGIN
          IF TG_OP = 'DELETE' THEN
            IF EXISTS (SELECT 1 FROM {s}.tenants WHERE id = OLD.tenant_id) THEN
              RAISE EXCEPTION 'Brief writer tombstone must remain for its workspace';
            END IF;
            RETURN OLD;
          END IF;
          expected_generation := OLD.generation;
          IF NEW.writer IS DISTINCT FROM OLD.writer THEN
            expected_generation := expected_generation + 1;
          END IF;
          IF ROW(NEW.tenant_id, NEW.user_id, NEW.alias_id, NEW.settings_id, NEW.settings_revision,
                 NEW.definition_hash, NEW.original_due_at, NEW.legacy_predecessor_job_id)
              IS DISTINCT FROM
             ROW(OLD.tenant_id, OLD.user_id, OLD.alias_id, OLD.settings_id, OLD.settings_revision,
                 OLD.definition_hash, OLD.original_due_at, OLD.legacy_predecessor_job_id)
             OR NEW.generation <> expected_generation
             OR (OLD.writer = 'hold' AND NEW.writer <> 'hold') THEN
            RAISE EXCEPTION 'Brief writer identity or generation changed incorrectly';
          END IF;
          RETURN NEW;
        END;
        $$"""
        )
    )
    op.execute(
        sa.text(
            f"CREATE TRIGGER {GUARD} BEFORE UPDATE OR DELETE ON {s}.{TABLE} "
            f"FOR EACH ROW EXECUTE FUNCTION {s}.{GUARD}()"
        )
    )
    op.execute(
        sa.text(
            f"""
        CREATE FUNCTION {s}.{GUARD}_truncate() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
          RAISE EXCEPTION 'Brief writer custody tombstones must not be truncated';
        END;
        $$"""
        )
    )
    op.execute(
        sa.text(
            f"CREATE TRIGGER {GUARD}_truncate BEFORE TRUNCATE ON {s}.{TABLE} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION {s}.{GUARD}_truncate()"
        )
    )


def downgrade():
    bind = op.get_bind()
    schema = bind.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    bind.execute(sa.text(f"LOCK TABLE {schema}.{TABLE} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if bind.scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {schema}.{TABLE})")):
        raise RuntimeError("Brief writer custody tombstones require a separately reviewed retirement")
    op.drop_table(TABLE, schema=settings.DB_SCHEMA)
    op.execute(sa.text(f"DROP FUNCTION {schema}.{GUARD}()"))
    op.execute(sa.text(f"DROP FUNCTION {schema}.{GUARD}_truncate()"))
