"""Name the social collection table explicitly without moving rows or grants."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "0189"
down_revision = "0188"
branch_labels = None
depends_on = None


def _rename(old, new):
    bind = op.get_bind()
    schema = settings.DB_SCHEMA
    quoted = bind.dialect.identifier_preparer.quote_schema(schema)
    bind.execute(sa.text(f"LOCK TABLE {quoted}.{old}, {quoted}.model_types IN ACCESS EXCLUSIVE MODE NOWAIT"))

    # PostgreSQL follows the relation OID for FKs and attached triggers, but
    # does not rewrite the lookup or the TG_TABLE_NAME branch in PL/pgSQL.
    definition = bind.execute(
        sa.text(
            """
            SELECT pg_get_functiondef(p.oid)
              FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = :schema AND p.proname = 'guard_task_binding'
               AND p.pronargs = 0 AND p.prorettype = 'trigger'::regtype
        """
        ),
        {"schema": schema},
    ).scalar_one()
    lookup = f".{old} WHERE id=NEW.source_id"
    dispatch = f"TG_TABLE_NAME='{old}'"
    if definition.count(lookup) != 1 or definition.count(dispatch) != 1:
        raise RuntimeError("Unexpected task binding guard")
    definition = definition.replace(lookup, f".{new} WHERE id=NEW.source_id").replace(
        dispatch, f"TG_TABLE_NAME='{new}'"
    )

    # An absent catalog row must stay absent. Never adopt another resource's
    # registration or rebuild grants to change the name of a table.
    registrations = bind.execute(
        sa.text(
            f"""
            SELECT resource_key, table_name FROM {quoted}.model_types
            WHERE resource_key = 'collection.source' OR table_name IN ('sources', 'social_sources')
        """
        )
    ).all()
    if registrations and registrations != [("collection.source", old)]:
        raise RuntimeError("Unexpected social source registration")
    op.rename_table(old, new, schema=schema)
    bind.exec_driver_sql(definition)
    bind.execute(
        sa.text(f"UPDATE {quoted}.model_types SET table_name = :name WHERE resource_key = 'collection.source'"),
        {"name": new},
    )


def upgrade():
    _rename("sources", "social_sources")


def downgrade():
    _rename("social_sources", "sources")
