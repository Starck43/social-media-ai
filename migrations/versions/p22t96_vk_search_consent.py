"""Dormant decision metadata and a lifecycle fence for personal VK SEARCH."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t96_vk_search_consent"
down_revision = "0176"
branch_labels = None
depends_on = None


def upgrade():
    schema = settings.DB_SCHEMA
    s = op.get_bind().dialect.identifier_preparer.quote_schema(schema)
    op.execute("SET LOCAL lock_timeout = '2s'")
    # No default and no backfill: an existing credential is not an authorization.
    op.add_column("user_credentials", sa.Column("vk_search_epoch", sa.Uuid(), nullable=True), schema=schema)
    op.create_table(
        "vk_search_consents",
        sa.Column("decision_id", sa.Uuid(), primary_key=True),
        sa.Column("contract_version", sa.Integer, nullable=False),
        sa.Column("tenant_id", sa.Integer, nullable=False),
        sa.Column("task_id", sa.Integer, nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("binding_name", sa.String(64), nullable=False),
        sa.Column("source_id", sa.Integer, nullable=False),
        sa.Column("principal_id", sa.Integer, sa.ForeignKey(f"{schema}.users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("reviewer_id", sa.Integer, sa.ForeignKey(f"{schema}.users.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "credential_id",
            sa.Integer,
            sa.ForeignKey(f"{schema}.user_credentials.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("credential_epoch", sa.Uuid(), nullable=False),
        sa.Column("definition_sha256", sa.String(64), nullable=False),
        sa.Column("authority_sha256", sa.String(64), nullable=False),
        sa.Column("evidence_sha256", sa.String(64), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id", "revision", "binding_name"],
            [f"{schema}.task_bindings.{key}" for key in ("tenant_id", "task_id", "revision", "name")],
            name="fk_vk_search_consent_binding",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "source_id"],
            [f"{schema}.sources.tenant_id", f"{schema}.sources.id"],
            name="fk_vk_search_consent_source",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("contract_version = 1", name="ck_vk_search_consent_version"),
        sa.CheckConstraint(
            "expires_at > decided_at AND (withdrawn_at IS NULL OR withdrawn_at >= decided_at)",
            name="ck_vk_search_consent_times",
        ),
        sa.CheckConstraint(
            "definition_sha256 ~ '^[0-9a-f]{64}$' AND authority_sha256 ~ '^[0-9a-f]{64}$' "
            "AND evidence_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_vk_search_consent_digests",
        ),
        sa.Index("ix_vk_search_consent_binding", "tenant_id", "task_id", "revision", "binding_name"),
        sa.Index("ix_vk_search_consent_source", "tenant_id", "source_id"),
        sa.Index("ix_vk_search_consent_credential", "credential_id"),
        sa.Index("ix_vk_search_consent_principal", "principal_id"),
        sa.Index("ix_vk_search_consent_reviewer", "reviewer_id"),
        schema=schema,
    )
    op.execute(
        f"""
        CREATE FUNCTION {s}.fence_vk_search_epoch() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            -- The ID fences a row incarnation; it is not a provider attestation.
            IF NEW.platform = 'vk' AND NEW.kind = 'user_token' AND NEW.is_active
                AND jsonb_typeof(NEW.meta::jsonb) = 'object'
                AND NOT (NEW.meta::jsonb ?| ARRAY['refresh_attempt', 'refresh_failed_at']) THEN
                NEW.vk_search_epoch := pg_catalog.gen_random_uuid();
            ELSE
                NEW.vk_search_epoch := NULL;
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER fence_vk_search_epoch BEFORE INSERT OR UPDATE ON {s}.user_credentials
        FOR EACH ROW EXECUTE FUNCTION {s}.fence_vk_search_epoch();
        CREATE FUNCTION {s}.guard_vk_search_consent() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF OLD.withdrawn_at IS NOT NULL OR NEW.withdrawn_at IS NULL
                    OR (to_jsonb(NEW) - 'withdrawn_at') IS DISTINCT FROM (to_jsonb(OLD) - 'withdrawn_at') THEN
                    RAISE EXCEPTION 'VK search decision only supports one-way withdrawal' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.withdrawn_at IS NOT NULL THEN
                RAISE EXCEPTION 'New VK search decision must not be withdrawn' USING ERRCODE = '23514';
            END IF;
            PERFORM 1 FROM {s}.task_bindings b
                JOIN {s}.sources src ON src.tenant_id = b.tenant_id AND src.id = b.source_id
                JOIN {s}.platforms p ON p.id = src.platform_id
                WHERE b.tenant_id = NEW.tenant_id AND b.task_id = NEW.task_id AND b.revision = NEW.revision
                  AND b.name = NEW.binding_name AND b.kind = 'social_source' AND src.id = NEW.source_id
                  AND src.lane_private AND src.source_type = 'SEARCH' AND p.platform_type = 'vk' AND p.is_active IS TRUE
                FOR SHARE OF b, src, p;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'VK search decision binding does not match' USING ERRCODE = '23514';
            END IF;
            PERFORM 1 FROM {s}.user_credentials c
                WHERE c.id = NEW.credential_id AND c.user_id = NEW.principal_id
                  AND c.is_active AND c.platform = 'vk' AND c.kind = 'user_token'
                  AND c.vk_search_epoch = NEW.credential_epoch
                FOR SHARE OF c;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'VK search decision credential epoch does not match' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER guard_vk_search_consent BEFORE INSERT OR UPDATE ON {s}.vk_search_consents
        FOR EACH ROW EXECUTE FUNCTION {s}.guard_vk_search_consent();
        """
    )


def downgrade():
    schema = settings.DB_SCHEMA
    bind = op.get_bind()
    s = bind.dialect.identifier_preparer.quote_schema(schema)
    op.execute(f"LOCK TABLE {s}.vk_search_consents, {s}.user_credentials IN ACCESS EXCLUSIVE MODE NOWAIT")
    if bind.scalar(sa.text(f"SELECT EXISTS (SELECT FROM {s}.vk_search_consents)")):
        raise RuntimeError("VK search decision metadata prevents downgrade")
    op.drop_table("vk_search_consents", schema=schema)
    op.execute(f"DROP FUNCTION {s}.guard_vk_search_consent()")
    op.execute(f"DROP TRIGGER fence_vk_search_epoch ON {s}.user_credentials")
    op.execute(f"DROP FUNCTION {s}.fence_vk_search_epoch()")
    op.drop_column("user_credentials", "vk_search_epoch", schema=schema)
