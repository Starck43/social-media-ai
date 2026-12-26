"""Normalize only names matching the retired automatic discovery writers."""

import hashlib

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t155_search_source_labels"
down_revision = "0190"
branch_labels = None
depends_on = None

_NEW_PREFIX = "Поиск по фразам: "
_SIGNATURES = {
    "vk": ("Поиск VK: ", "search", "auto"),
    "telegram": ("Поиск Telegram: ", "tg_search", "user"),
}


def _positive_int(value):
    return type(value) is int and 0 < value <= 2_147_483_647


def _legacy_prefix(row):
    """Match the frozen 0190 producer contract, never a current runtime helper."""
    signature = _SIGNATURES.get(row["platform"])
    params = row["params"]
    owner = row["owner_user_id"]
    if signature is None or type(params) is not dict or not _positive_int(owner):
        return None
    prefix, namespace, mode = signature
    query = params.get("query")
    if (
        type(query) is not str
        or not 1 <= len(query) <= 200
        or query.strip() != query
        or query.splitlines() != [query]
        or row["name"] != prefix + query[:180]
    ):
        return None
    if namespace == "search":
        # 4d102e42e used only the query; 24f62520c added explicit auto.
        if set(params) != {"query"} and (set(params) != {"query", "mode"} or params["mode"] != mode):
            return None
    else:
        binding = params.get("telegram_authorization")
        token_owner = params.get("token_owner")
        if (
            set(params) != {"query", "mode", "token_owner", "telegram_authorization"}
            or params["mode"] != mode
            or not _positive_int(token_owner)
            or token_owner != owner
            or type(binding) is not dict
            or set(binding) != {"grant_id", "authorization_revision"}
            or not all(_positive_int(value) for value in binding.values())
        ):
            return None
    try:
        fingerprint = hashlib.sha256(query.encode()).hexdigest()[:32]
    except UnicodeEncodeError:
        return None
    return prefix if row["external_id"] == f"{namespace}:{owner}:{fingerprint}" else None


def _locked_tables():
    if op.get_context().as_sql:
        raise RuntimeError("Search label migration requires a live transaction and source inventory")
    conn = op.get_bind()
    schema = conn.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    sources, platforms = f"{schema}.social_sources", f"{schema}.platforms"
    # Freeze the platform assignment and verified source identities. Refuse
    # contention instead of waiting for an active source writer to drain.
    conn.execute(sa.text(f"LOCK TABLE {platforms} IN SHARE MODE NOWAIT"))
    conn.execute(sa.text(f"LOCK TABLE {sources} IN SHARE ROW EXCLUSIVE MODE NOWAIT"))
    return conn, schema, sources, platforms


def upgrade():
    conn, schema, sources, platforms = _locked_tables()
    candidates = conn.execute(
        sa.text(
            f"""
            SELECT s.id, s.tenant_id, s.name, s.params, s.owner_user_id, s.external_id, p.platform_type::text AS platform
            FROM {sources} AS s JOIN {platforms} AS p ON p.id = s.platform_id
            WHERE s.source_type = 'SEARCH' AND NOT s.lane_private
              AND s.is_active IS TRUE AND p.is_active IS TRUE
              AND s.owner_task_id IS NULL AND s.owner_card_id IS NULL
              AND ((p.platform_type = 'vk' AND starts_with(s.name, :vk))
                OR (p.platform_type = 'telegram' AND starts_with(s.name, :telegram)))
        """
        ),
        {platform: signature[0] for platform, signature in _SIGNATURES.items()},
    ).mappings()
    # Row locks match the verified source's concrete member and (for
    # Telegram) exact grant. Refuse contention rather than rename against
    # concurrently revoked metadata or lock unrelated workspace accounts.
    active_member = sa.text(
        f"""
        SELECT 1 FROM {schema}.tenant_users AS m
        JOIN {schema}.tenants AS t ON t.id = m.tenant_id
        JOIN {schema}.users AS u ON u.id = m.user_id
        WHERE m.tenant_id = :tenant_id AND m.user_id = :owner
          AND m.channel = 'web' AND m.is_active IS TRUE
          AND t.is_active IS TRUE AND u.is_active IS TRUE
        LIMIT 1 FOR SHARE OF m, t, u NOWAIT
    """
    )
    # No envelope is projected/decrypted. A boolean comparison refuses an
    # empty one, as at the actual Telegram grant-selection boundary.
    telegram_grant = sa.text(
        f"""
        SELECT 1 FROM {schema}.workspace_authorization_grants AS g
        JOIN {schema}.personal_connector_authorizations AS a
          ON a.id = g.authorization_id AND a.owner_user_id = g.owner_user_id
        WHERE g.id = :grant_id AND g.tenant_id = :tenant_id AND g.owner_user_id = :owner
          AND g.is_active IS TRUE AND g.authorization_revision = :revision
          AND a.provider_id = 'telegram' AND a.auth_method = 'mtproto'
          AND a.state = 'active' AND a.revision = :revision AND a.secret_encrypted <> ''
        FOR SHARE OF g, a NOWAIT
    """
    )
    update = sa.text(
        f"""
        UPDATE {sources}
        SET name = :new_prefix || substring(name FROM :offset)
        WHERE id = :id AND tenant_id = :tenant_id
    """
    )
    for row in candidates:
        prefix = _legacy_prefix(row)
        if prefix is None:
            continue
        owner = {"tenant_id": row["tenant_id"], "owner": row["owner_user_id"]}
        if not conn.scalar(active_member, owner):
            continue
        if row["platform"] == "telegram":
            binding = row["params"]["telegram_authorization"]
            if not conn.scalar(
                telegram_grant,
                {
                    "grant_id": binding["grant_id"],
                    **owner,
                    "revision": binding["authorization_revision"],
                },
            ):
                continue
        # The suffix is already verified; keep it inside the database
        # rather than placing query/customer text in SQL parameters.
        result = conn.execute(
            update,
            {"new_prefix": _NEW_PREFIX, "offset": len(prefix) + 1, "id": row["id"], "tenant_id": row["tenant_id"]},
        )
        if result.rowcount != 1:
            raise RuntimeError("Search label candidate disappeared under the migration lock")


def downgrade():
    conn, _, sources, platforms = _locked_tables()
    # Names and params can be edited; SEARCH platform/type/external_id are
    # immutable through the source editor. The namespace catches even a
    # custom label written after upgrade. Ordinary populated rows outside
    # this scope do not block a no-op downgrade, and no inverse rewrites a name.
    possible_migration = conn.scalar(
        sa.text(
            f"""
            SELECT EXISTS (
                SELECT FROM {sources} AS s JOIN {platforms} AS p ON p.id = s.platform_id
                WHERE s.source_type = 'SEARCH' AND p.platform_type IN ('vk', 'telegram')
                  AND (starts_with(s.name, :new_prefix)
                    OR starts_with(s.external_id, :vk_namespace)
                    OR starts_with(s.external_id, :telegram_namespace))
            )
        """
        ),
        {"new_prefix": _NEW_PREFIX, "vk_namespace": "search:", "telegram_namespace": "tg_search:"},
    )
    if possible_migration:
        raise RuntimeError("Search label downgrade refused: restore the reviewed pre-upgrade backup")
