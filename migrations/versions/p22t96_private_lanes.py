"""Keep a private lane private across the loss of its owner (expansion only)."""

import sqlalchemy as sa
from alembic import context, op

from app.core.config import settings
from migrations.bridges.p22t96_ownership import inventory, reviewed_private_ids

revision = "p22t96_private_lanes"
down_revision = "0175"
branch_labels = None
depends_on = None


def _change_delete_action(schema, action):
    # The bootstrap DDL and a metadata-created 0175 fixture can have different FK names.
    keys = sa.inspect(op.get_bind()).get_foreign_keys("sources", schema=schema)
    (key,) = [fk for fk in keys if fk["constrained_columns"] == ["owner_task_id"]]
    if key["referred_table"] != "agent_tasks" or key["referred_columns"] != ["id"]:
        raise RuntimeError("unexpected source owner foreign key")
    op.drop_constraint(key["name"], "sources", schema=schema, type_="foreignkey")
    op.create_foreign_key(
        "fk_sources_owner_task_id",
        "sources",
        "agent_tasks",
        ["owner_task_id"],
        ["id"],
        source_schema=schema,
        referent_schema=schema,
        ondelete=action,
    )


def upgrade():
    schema = settings.DB_SCHEMA
    s = op.get_bind().dialect.identifier_preparer.quote_schema(schema)
    op.execute(f"LOCK TABLE {s}.sources IN ACCESS EXCLUSIVE MODE NOWAIT")
    # Re-check the reviewed evidence under a writer drain, not just a
    # source lock. Do not wait on jobs or an in-flight collection.
    op.execute(f"LOCK TABLE {s}.jobs, {s}.task_bindings, {s}.collection_seen, {s}.collected_items IN SHARE MODE NOWAIT")
    bind = op.get_bind()
    snapshot = inventory(bind, schema)
    released = reviewed_private_ids(snapshot, context.get_x_argument(as_dictionary=True))
    reviewed = [row["source_id"] for row in snapshot["ownerless"]]
    op.add_column("sources", sa.Column("lane_private", sa.Boolean), schema=schema)
    op.add_column("sources", sa.Column("owner_card_id", sa.Integer), schema=schema)
    # A legacy integer is never a Task ID. Preserve the running owner until a
    # separately reviewed handoff. Only proven shared rows retain shared access.
    op.execute(f"UPDATE {s}.sources SET lane_private = TRUE WHERE owner_task_id IS NOT NULL")
    if reviewed:
        bind.execute(
            sa.text(
                f"UPDATE {s}.sources SET lane_private = (id = ANY(CAST(:released AS integer[]))), "
                "is_active = CASE WHEN id = ANY(CAST(:released AS integer[])) THEN FALSE ELSE is_active END "
                "WHERE owner_task_id IS NULL AND id = ANY(:reviewed)"
            ),
            {"reviewed": reviewed, "released": released},
        )
    # Unclassified rows remain NULL and must abort the transition. The shared
    # default applies to new rows only, never to pre-existing ownerless sources.
    op.alter_column("sources", "lane_private", nullable=False, server_default=sa.false(), schema=schema)
    _change_delete_action(schema, "SET NULL")
    op.create_foreign_key(
        "fk_source_owner_card",
        "sources",
        "tasks",
        ["tenant_id", "owner_card_id"],
        ["tenant_id", "id"],
        source_schema=schema,
        referent_schema=schema,
        ondelete="SET NULL (owner_card_id)",
    )
    op.create_index("ix_source_owner_card", "sources", ["tenant_id", "owner_card_id"], schema=schema)
    op.create_check_constraint(
        "ck_source_lane_lifetime",
        "sources",
        "(owner_task_id IS NULL OR owner_card_id IS NULL) AND "
        "(CASE WHEN lane_private THEN (owner_task_id IS NOT NULL OR NOT is_active) "
        "ELSE owner_task_id IS NULL AND owner_card_id IS NULL END)",
        schema=schema,
    )
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {s}.preserve_source_lane()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND OLD.lane_private THEN
                IF (NEW.owner_task_id IS NOT NULL AND NEW.owner_task_id IS DISTINCT FROM OLD.owner_task_id)
                    OR (NEW.owner_card_id IS NOT NULL AND NEW.owner_card_id IS DISTINCT FROM OLD.owner_card_id) THEN
                    RAISE EXCEPTION 'source lane cannot be reassigned' USING ERRCODE = '23514';
                END IF;
                NEW.lane_private := TRUE;
            END IF;
            IF NEW.owner_card_id IS NOT NULL OR NEW.owner_task_id IS NOT NULL THEN
                NEW.lane_private := TRUE;
            END IF;
            IF NEW.lane_private AND NEW.owner_task_id IS NULL THEN
                NEW.is_active := FALSE;
            END IF;
            RETURN NEW;
        END;
        $$
    """
    )
    op.execute(
        f"""
        CREATE TRIGGER preserve_source_lane BEFORE INSERT OR UPDATE OF
            owner_task_id, owner_card_id, lane_private, is_active ON {s}.sources
        FOR EACH ROW EXECUTE FUNCTION {s}.preserve_source_lane()
    """
    )


def downgrade():
    schema = settings.DB_SCHEMA
    bind = op.get_bind()
    s = bind.dialect.identifier_preparer.quote_schema(schema)
    op.execute(f"LOCK TABLE {s}.sources IN ACCESS EXCLUSIVE MODE NOWAIT")
    if bind.scalar(sa.text(f"SELECT EXISTS (SELECT FROM {s}.sources WHERE lane_private)")):
        raise RuntimeError("private source state cannot be represented safely before T96")
    op.execute(f"DROP TRIGGER preserve_source_lane ON {s}.sources")
    op.execute(f"DROP FUNCTION {s}.preserve_source_lane()")
    op.drop_constraint("ck_source_lane_lifetime", "sources", schema=schema, type_="check")
    op.drop_index("ix_source_owner_card", table_name="sources", schema=schema)
    op.drop_constraint("fk_source_owner_card", "sources", schema=schema, type_="foreignkey")
    _change_delete_action(schema, "CASCADE")
    op.drop_column("sources", "owner_card_id", schema=schema)
    op.drop_column("sources", "lane_private", schema=schema)
