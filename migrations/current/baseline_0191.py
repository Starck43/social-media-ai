"""Immutable, opt-in PostgreSQL 16 fresh initial schema at contracted 0191."""

import re
from hashlib import sha256
from json import loads
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "baseline_0191"
down_revision = None
branch_labels = None
depends_on = None

_SQL_PATH = Path(__file__).with_suffix(".sql")
_REFERENCE_PATH = Path(__file__).with_name("baseline_0191_reference.json")
_SQL_SHA256 = "1d7d5a26dadf49c90ea5931c3d6ce611191ec3ea33d9d06f3d66bc8b83be5e69"
_REFERENCE_SHA256 = "9add1364135241197ae7335532ff7995f0a1e7a5d62d06b14967f4b1fead4ce7"
_VERSION_SECTIONS = {
    "alembic_version; Type: TABLE; Schema: public; Owner: -",
    "alembic_version alembic_version_pkc; Type: CONSTRAINT; Schema: public; Owner: -",
}
_DUMP_SECTION = re.compile(r"(?m)^--\n-- Name: ([^\n]+)\n--\n")
# Preserve operator-configured timeouts and require UTF8/on before parsing;
# the other dump settings are genuinely needed only within its DDL.
_DUMP_SETTINGS = {
    "SET statement_timeout = 0;": "",
    "SET lock_timeout = 0;": "",
    "SET idle_in_transaction_session_timeout = 0;": "",
    "SET client_encoding = 'UTF8';": "",
    "SET standard_conforming_strings = on;": "",
    "SELECT pg_catalog.set_config('search_path', '', false);": "SELECT pg_catalog.set_config('search_path', '', true);",
    "SET check_function_bodies = false;": "SET LOCAL check_function_bodies = false;",
    "SET xmloption = content;": "SET LOCAL xmloption = content;",
    "SET client_min_messages = warning;": "SET LOCAL client_min_messages = warning;",
    "SET row_security = off;": "SET LOCAL row_security = off;",
    "SET default_table_access_method = heap;": "SET LOCAL default_table_access_method = heap;",
}
_RESTORE_SETTINGS = (
    "search_path",
    "check_function_bodies",
    "xmloption",
    "client_min_messages",
    "row_security",
    "default_table_access_method",
)
_EMPTY_DB = sa.text(
    """
SELECT pg_catalog.current_setting('server_version_num')::integer / 10000 = 16
   AND pg_catalog.current_setting('client_encoding') = 'UTF8'
   AND pg_catalog.current_setting('server_encoding') = 'UTF8'
   AND pg_catalog.current_setting('standard_conforming_strings') = 'on'
   AND NOT EXISTS (
       SELECT FROM pg_catalog.pg_namespace
       WHERE nspname NOT IN ('public', 'pg_catalog', 'pg_toast', 'information_schema')
   )
   AND NOT EXISTS (SELECT FROM pg_catalog.pg_extension WHERE extname <> 'plpgsql')
   AND NOT EXISTS (
       SELECT FROM pg_catalog.pg_stat_activity
       WHERE datname = pg_catalog.current_database() AND pid <> pg_catalog.pg_backend_pid()
         AND backend_type = 'client backend'
   )
   AND EXISTS (
       SELECT FROM pg_catalog.pg_class c
       WHERE c.oid = pg_catalog.to_regclass('public.alembic_version')::oid
         AND c.relkind = 'r' AND c.relpersistence = 'p' AND NOT c.relrowsecurity
         AND (
             SELECT pg_catalog.array_agg(a.attname ORDER BY a.attnum)
             FROM pg_catalog.pg_attribute a
             WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
         ) = ARRAY['version_num']::pg_catalog.name[]
         AND EXISTS (
             SELECT FROM pg_catalog.pg_attribute a
             WHERE a.attrelid = c.oid AND a.attname = 'version_num' AND NOT a.attisdropped
               AND a.attnotnull AND NOT a.atthasdef AND a.attidentity = '' AND a.attgenerated = ''
               AND pg_catalog.format_type(a.atttypid, a.atttypmod) = 'character varying(32)'
         )
   )
   AND NOT EXISTS (
       SELECT FROM pg_catalog.pg_class c
       JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = 'public'
         AND c.oid IS DISTINCT FROM pg_catalog.to_regclass('public.alembic_version')::oid
         AND NOT (
             c.relname = 'alembic_version_pkc' AND c.relkind = 'i'
             AND EXISTS (
                 SELECT FROM pg_catalog.pg_index i
                 WHERE i.indexrelid = c.oid AND i.indisprimary
                   AND i.indrelid = pg_catalog.to_regclass('public.alembic_version')::oid
             )
         )
   )
   AND NOT EXISTS (
       SELECT FROM pg_catalog.pg_type t
       JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace
       WHERE n.nspname = 'public'
         AND NOT EXISTS (
             SELECT FROM pg_catalog.pg_type marker
             WHERE marker.typrelid = pg_catalog.to_regclass('public.alembic_version')::oid
               AND t.oid IN (marker.oid, marker.typarray)
         )
   )
   AND NOT EXISTS (
       SELECT FROM pg_catalog.pg_depend d
       WHERE d.refclassid = 'pg_catalog.pg_namespace'::pg_catalog.regclass
         AND d.refobjid = CAST('public' AS pg_catalog.regnamespace)
         AND d.classid NOT IN ('pg_catalog.pg_class'::pg_catalog.regclass, 'pg_catalog.pg_type'::pg_catalog.regclass)
   )
"""
)
_GET_SETTING = sa.text("SELECT pg_catalog.current_setting(:key)")
_SET_LOCAL = sa.text("SELECT pg_catalog.set_config(:key, :value, true)")


def _render_sql(snapshot: bytes) -> str:
    if sha256(snapshot).hexdigest() != _SQL_SHA256:
        raise ValueError("Frozen initial SQL does not match the reviewed artifact")
    sql = snapshot.decode("utf-8")
    headers = list(_DUMP_SECTION.finditer(sql))
    if not headers:
        raise ValueError("Frozen dump has no reviewed sections")
    omitted = []
    kept = [sql[: headers[0].start()]]
    for position, header in enumerate(headers):
        end = headers[position + 1].start() if position + 1 < len(headers) else len(sql)
        if header[1] in _VERSION_SECTIONS:
            omitted.append(header[1])
        else:
            kept.append(sql[header.start() : end])
    if len(omitted) != 2 or set(omitted) != _VERSION_SECTIONS:
        raise ValueError("Expected exactly the two reviewed Alembic marker sections")
    sql = "".join(kept)
    for original, replacement in _DUMP_SETTINGS.items():
        pattern = re.compile(r"(?m)^" + re.escape(original) + r"$")
        sql, count = pattern.subn(lambda _match: replacement, sql)
        if count != 1:
            raise ValueError("Frozen dump settings do not match the reviewed preamble")
    if re.search(r"(?m)^SET (?!LOCAL )", sql):
        raise ValueError("Unexpected non-local dump setting")
    return sql


def _clean_target(connection, schema: str) -> None:
    if schema != "public" or connection.dialect.name != "postgresql" or connection.dialect.driver != "psycopg":
        raise RuntimeError("The opt-in initial graph requires PostgreSQL/psycopg with DB_SCHEMA=public")
    if not connection.in_transaction():
        raise RuntimeError("Initial schema must be installed in one Alembic transaction")
    lock = sa.text("SELECT pg_catalog.pg_try_advisory_xact_lock(:namespace, 1)")
    if not connection.execute(lock, {"namespace": 0x50375410}).scalar_one():
        raise RuntimeError("Another initial installer holds the database lock")
    if not connection.execute(_EMPTY_DB).scalar_one():
        raise RuntimeError("Initial schema requires a new empty PostgreSQL 16 UTF8 database")
    # Alembic creates/owns this relation before invoking an upgrade.
    if connection.execute(sa.text("SELECT EXISTS (SELECT FROM public.alembic_version)")).scalar_one():
        raise RuntimeError("Initial schema cannot adopt an existing migration marker")


def _seed_reference(connection) -> None:
    data = _REFERENCE_PATH.read_bytes()
    if sha256(data).hexdigest() != _REFERENCE_SHA256:
        raise ValueError("Frozen initial reference rows do not match the reviewed input")
    reference = loads(data)
    platforms = sa.table(
        "platforms",
        sa.column(
            "platform_type",
            postgresql.ENUM("vk", "telegram", "max", name="platform_type", schema="public", create_type=False),
        ),
        sa.column("name"),
        sa.column("base_url"),
        sa.column("is_active"),
        schema="public",
    )
    templates = sa.table(
        "scenario_templates",
        *[
            sa.column(name)
            for name in (
                "slug",
                "name",
                "description",
                "task_type",
                "thinking_effort",
                "include_media",
                "base_prompt",
                "is_active",
                "sort_order",
            )
        ],
        *(sa.column(name, sa.JSON()) for name in ("content_types", "analysis_types", "prompt_variables", "scope")),
        schema="public",
    )
    # This revision only runs against an empty database. Conflicts are errors,
    # never rewrites, and rolling back the transaction also rolls back the DDL.
    connection.execute(platforms.insert(), reference["platforms"])
    connection.execute(templates.insert(), reference["scenario_templates"])


def _install(connection, schema: str) -> None:
    _clean_target(connection, schema)
    sql = _render_sql(_SQL_PATH.read_bytes())
    old = {key: connection.execute(_GET_SETTING, {"key": key}).scalar_one() for key in _RESTORE_SETTINGS}
    # Send a pinned schema-only dump without driver substitutions or psql
    # meta-commands; this cursor shares the active Alembic transaction.
    with connection.connection.driver_connection.cursor() as cursor:
        cursor.execute(sql, prepare=False)
    for key, value in old.items():
        connection.execute(_SET_LOCAL, {"key": key, "value": value})
    _seed_reference(connection)


def upgrade() -> None:
    from app.core.config import settings

    if op.get_context().as_sql:
        raise RuntimeError("Use the online opt-in initial graph on a validated empty database")
    _install(op.get_bind(), settings.DB_SCHEMA)


def downgrade() -> None:
    raise RuntimeError("Initial schema is irreversible; restore from a separately reviewed backup")
