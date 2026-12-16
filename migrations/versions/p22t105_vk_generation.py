"""Invalidate a personal VK generation on every vault write. No access is granted."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t105_vk_generation"
down_revision = "0181"
branch_labels = None
depends_on = None


def upgrade():
    schema = settings.DB_SCHEMA
    s = op.get_bind().dialect.identifier_preparer.quote_schema(schema)
    op.execute("SET LOCAL lock_timeout = '2s'")
    # A pre-existing row has no generation. Only future committed mutations
    # can leave a fence; no default, backfill or inferred OAuth success.
    op.add_column("user_credentials", sa.Column("vk_search_generation", sa.Uuid(), nullable=True), schema=schema)
    op.execute(
        f"""
        CREATE FUNCTION {s}.fence_vk_search_generation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            NEW.vk_search_generation := NULL;
            IF NEW.platform = 'vk' AND NEW.kind = 'user_token' AND NEW.is_active
                AND pg_catalog.jsonb_typeof(NEW.meta::jsonb) = 'object'
                AND NOT pg_catalog.jsonb_exists_any(NEW.meta::jsonb, ARRAY['refresh_attempt', 'refresh_failed_at']) THEN
                NEW.vk_search_generation := pg_catalog.gen_random_uuid();
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(f"REVOKE EXECUTE ON FUNCTION {s}.fence_vk_search_generation() FROM PUBLIC")
    op.execute(
        f"""
        CREATE TRIGGER fence_vk_search_generation BEFORE INSERT OR UPDATE ON {s}.user_credentials
        FOR EACH ROW EXECUTE FUNCTION {s}.fence_vk_search_generation()
        """
    )


def downgrade():
    schema = settings.DB_SCHEMA
    bind = op.get_bind()
    s = bind.dialect.identifier_preparer.quote_schema(schema)
    op.execute(f"LOCK TABLE {s}.user_credentials IN ACCESS EXCLUSIVE MODE NOWAIT")
    if bind.scalar(sa.text(f"SELECT EXISTS (SELECT FROM {s}.user_credentials WHERE vk_search_generation IS NOT NULL)")):
        raise RuntimeError("Existing VK credential generations prevent downgrade")
    op.execute(f"DROP TRIGGER fence_vk_search_generation ON {s}.user_credentials")
    op.execute(f"DROP FUNCTION {s}.fence_vk_search_generation()")
    op.drop_column("user_credentials", "vk_search_generation", schema=schema)
