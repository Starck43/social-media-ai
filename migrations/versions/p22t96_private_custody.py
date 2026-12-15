"""Unallocated, dormant private custody receipts. No trust provisioning or backfill."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t96_private_custody"
down_revision = "p22t96_vk_search_consent"
branch_labels = None
depends_on = None


def upgrade():
    schema = settings.DB_SCHEMA
    s = op.get_bind().dialect.identifier_preparer.quote_schema(schema)
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.execute(f"LOCK TABLE {s}.sources IN ACCESS EXCLUSIVE MODE NOWAIT")
    op.create_table(
        "vk_custody_receipts",
        sa.Column("tenant_id", sa.Integer, nullable=False),
        sa.Column("decision_id", sa.Uuid(), primary_key=True),
        sa.Column("reverse", sa.Boolean, primary_key=True),
        sa.Column("source_id", sa.Integer, nullable=False),
        sa.Column("original_schedule", sa.Integer, nullable=False),
        sa.Column("task_id", sa.Integer, nullable=False),
        sa.Column("operator_id", sa.Integer, nullable=False),
        sa.Column("reviewer_id", sa.Integer, nullable=False),
        sa.Column("first_due", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cursor_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consent_version", sa.String(24), nullable=False),
        sa.Column("evidence", sa.String(64), nullable=False),
        sa.Column("settlement", sa.String(64)),
        sa.Column("seal", sa.String(64), nullable=False),
        sa.Column("challenge", sa.String(64)),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.Column("consumed_xid", sa.String(24)),
        sa.Index("uq_vk_custody_direction", "tenant_id", "source_id", "reverse", unique=True),
        sa.CheckConstraint(
            "operator_id <> reviewer_id AND challenge IS NULL AND first_due <= cursor_at AND "
            "(reverse OR (first_due = cursor_at AND settlement IS NULL)) AND "
            "(consumed_at IS NULL) = (consumed_xid IS NULL)",
            name="ck_vk_custody_receipt",
        ),
        schema=schema,
    )
    op.execute(f"REVOKE ALL ON {s}.vk_custody_receipts FROM PUBLIC")
    op.execute(
        f"""
        CREATE FUNCTION {s}.seal_vk_custody() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- Extra hard stop for the dormant revision. The test environment is
    -- not authority: require the owner-only sealed decision as well.
    IF TG_TABLE_SCHEMA <> 't12_drill' OR pg_catalog.inet_server_addr() IS NOT NULL
        OR pg_catalog.current_setting('listen_addresses') <> '' THEN
        RAISE EXCEPTION 'custody inactive' USING ERRCODE = '23514';
    END IF;
    IF TG_OP NOT IN ('INSERT', 'UPDATE') OR current_user IS DISTINCT FROM
        pg_catalog.pg_get_userbyid((SELECT relowner FROM pg_catalog.pg_class WHERE oid = TG_RELID)) THEN
        RAISE EXCEPTION 'sealed custody record' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.challenge IS NOT NULL OR NEW.consumed_at IS NOT NULL OR NEW.consumed_xid IS NOT NULL THEN
            RAISE EXCEPTION 'invalid initial custody' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;
    IF OLD.consumed_at IS NOT NULL OR NEW.challenge IS NULL
        OR (to_jsonb(NEW) - 'challenge') IS DISTINCT FROM (to_jsonb(OLD) - 'challenge')
        OR pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(NEW.challenge, 'UTF8')), 'hex') <> OLD.seal THEN
        RAISE EXCEPTION 'unreviewed custody movement' USING ERRCODE = '23514';
    END IF;
    IF NEW.reverse AND NOT EXISTS (
        SELECT FROM {s}.vk_custody_receipts r WHERE r.decision_id = NEW.decision_id AND NOT r.reverse
        AND r.consumed_at IS NOT NULL AND r.source_id = NEW.source_id AND r.evidence = NEW.evidence
        AND r.first_due = NEW.first_due AND r.consent_version = NEW.consent_version
        AND r.original_schedule = NEW.original_schedule
        AND r.task_id = NEW.task_id AND r.tenant_id = NEW.tenant_id
    ) THEN
        RAISE EXCEPTION 'missing first tenure' USING ERRCODE = '23514';
    END IF;
    NEW.challenge := NULL;
    NEW.consumed_at := pg_catalog.clock_timestamp();
    NEW.consumed_xid := pg_catalog.pg_current_xact_id()::text;
    RETURN NEW;
END;
        $$;
        CREATE FUNCTION {s}.apply_vk_custody() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM {s}.vk_search_consents c
        JOIN {s}.user_credentials u ON u.id = c.credential_id AND u.user_id = c.principal_id
        JOIN {s}.task_triggers t ON t.tenant_id = c.tenant_id AND t.task_id = c.task_id AND t.revision = c.revision
        JOIN {s}.agent_tasks a ON a.tenant_id = c.tenant_id AND a.id = NEW.original_schedule
        JOIN {s}.legacy_task_ids l ON l.tenant_id = c.tenant_id AND l.task_id = c.task_id
            AND l.legacy_namespace = 'agent' AND l.legacy_id = a.id AND l.resolution = 'mapped'
        WHERE c.decision_id = NEW.decision_id AND c.evidence_sha256 = NEW.evidence
        AND c.tenant_id = NEW.tenant_id AND c.task_id = NEW.task_id AND c.source_id = NEW.source_id
        AND c.principal_id = NEW.operator_id AND c.reviewer_id = NEW.reviewer_id
        AND c.withdrawn_at IS NULL AND c.xmin::text = NEW.consent_version
        AND u.is_active AND u.vk_search_epoch = c.credential_epoch
        AND c.decided_at <= NEW.consumed_at AND NEW.consumed_at < c.expires_at AND NEW.consumed_at < NEW.cursor_at
        AND NOT t.enabled AND t.next_due_at IS NULL AND NOT a.is_active AND a.next_run_at IS NULL
        FOR SHARE OF c, u, t, a, l NOWAIT;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'inactive custody proof' USING ERRCODE = '23514';
    END IF;
    UPDATE {s}.sources SET owner_task_id = CASE WHEN NEW.reverse THEN NEW.original_schedule END,
        owner_card_id = CASE WHEN NOT NEW.reverse THEN NEW.task_id END
        WHERE tenant_id = NEW.tenant_id AND id = NEW.source_id AND lane_private AND NOT is_active
          AND source_type = 'SEARCH' AND owner_user_id IS NULL
          AND ((NOT NEW.reverse AND owner_task_id = NEW.original_schedule AND owner_card_id IS NULL)
            OR (NEW.reverse AND owner_card_id = NEW.task_id AND owner_task_id IS NULL));
    IF NOT FOUND THEN
        RAISE EXCEPTION 'custody pair drift' USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
        $$;
        CREATE OR REPLACE FUNCTION {s}.preserve_source_lane() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.lane_private THEN
        IF (NEW.owner_task_id IS NOT NULL AND NEW.owner_task_id IS DISTINCT FROM OLD.owner_task_id)
            OR (NEW.owner_card_id IS NOT NULL AND NEW.owner_card_id IS DISTINCT FROM OLD.owner_card_id) THEN
            -- A normal reassignment is still forbidden, even to the former holder.
            -- Only the nested, exact-pair change consumed in this transaction can pass.
            IF pg_catalog.pg_trigger_depth() <> 2 OR OLD.is_active OR NEW.is_active
                OR OLD.tenant_id IS DISTINCT FROM NEW.tenant_id OR OLD.id IS DISTINCT FROM NEW.id THEN
                RAISE EXCEPTION 'source lane cannot be reassigned' USING ERRCODE = '23514';
            END IF;
            PERFORM 1 FROM {s}.vk_custody_receipts r
            WHERE r.tenant_id = OLD.tenant_id AND r.source_id = OLD.id
              AND r.consumed_xid = pg_catalog.pg_current_xact_id()::text
              AND current_user = pg_catalog.pg_get_userbyid(
                  (SELECT relowner FROM pg_catalog.pg_class WHERE oid = r.tableoid))
              AND ((NOT r.reverse AND OLD.owner_task_id = r.original_schedule AND OLD.owner_card_id IS NULL
                   AND NEW.owner_card_id = r.task_id AND NEW.owner_task_id IS NULL)
                OR (r.reverse AND OLD.owner_card_id = r.task_id AND OLD.owner_task_id IS NULL
                   AND NEW.owner_task_id = r.original_schedule AND NEW.owner_card_id IS NULL));
            IF NOT FOUND THEN
                RAISE EXCEPTION 'source lane cannot be reassigned' USING ERRCODE = '23514';
            END IF;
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
        $$;
        CREATE TRIGGER seal_vk_custody BEFORE INSERT OR UPDATE OR DELETE ON {s}.vk_custody_receipts
        FOR EACH ROW EXECUTE FUNCTION {s}.seal_vk_custody();
        CREATE TRIGGER keep_vk_custody BEFORE TRUNCATE ON {s}.vk_custody_receipts
        FOR EACH STATEMENT EXECUTE FUNCTION {s}.seal_vk_custody();
        CREATE TRIGGER apply_vk_custody AFTER UPDATE ON {s}.vk_custody_receipts
        FOR EACH ROW EXECUTE FUNCTION {s}.apply_vk_custody();
        """
    )


def downgrade():
    schema = settings.DB_SCHEMA
    bind = op.get_bind()
    s = bind.dialect.identifier_preparer.quote_schema(schema)
    op.execute(f"LOCK TABLE {s}.sources, {s}.vk_custody_receipts IN ACCESS EXCLUSIVE MODE NOWAIT")
    if bind.scalar(sa.text(f"SELECT EXISTS (SELECT FROM {s}.vk_custody_receipts)")):
        raise RuntimeError("custody history prevents downgrade")
    # Match 0176's stored PL/pgSQL body verbatim, including whitespace.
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
    op.drop_table("vk_custody_receipts", schema=schema)
    op.execute(f"DROP FUNCTION {s}.apply_vk_custody()")
    op.execute(f"DROP FUNCTION {s}.seal_vk_custody()")
