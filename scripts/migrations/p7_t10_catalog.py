"""Read-only schema-contract comparison for the P7-T10 disposable reference pair.

This is a verification helper, not an installer or an adoption command. Call
with two already-open, read-only REPEATABLE READ transactions on disposable
PostgreSQL clusters. It never reads application rows, executes DDL, or stamps
a database. A matching result does not prove data preservation on adoption.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from scripts.migrations.q14_compare_schemas import _catalog, _rows

LEGACY_REVISION = "0191"
INITIAL_REVISION = "baseline_0191"
_FIXTURES = {
    "legacy": re.compile(r"(?:t101clone[0-9]+|p7t10_legacy(?:_[0-9]+)?)"),
    "initial": re.compile(r"p7t10_initial(?:_[0-9]+)?"),
}
_REVISIONS = {"legacy": LEGACY_REVISION, "initial": INITIAL_REVISION}
_CLUSTER = re.compile(r"p7-?t10(?:[_-][a-z0-9_-]+)?")
_REQUIRED = {"tasks", "social_sources", "task_notes"}
_RETIRED = {"agent_tasks", "agent_task_sources", "sources"}

_TARGET = """
SELECT current_database() AS name,
       inet_server_addr() IS NULL AND current_setting('listen_addresses') = '' AS socket_only,
       current_setting('cluster_name') AS cluster,
       current_setting('transaction_read_only') = 'on' AS read_only,
       current_setting('transaction_isolation') = 'repeatable read' AS repeatable,
       current_setting('server_version_num')::integer AS server_version
"""

# Q-14 covers semantic constraints, indexes, enums, sequences, functions and
# triggers. Compare additional metadata it did not need, including raw ACLs
# (NULL, empty and explicit grants remain distinct), RLS, and view definitions.
_SECURITY = {
    "schema_access": """
        SELECT pg_get_userbyid(nspowner) AS owner, nspacl::text AS acl
        FROM pg_namespace WHERE nspname = 'public'
    """,
    "relation_access": """
        SELECT c.relname, c.relkind, c.relpersistence, c.relrowsecurity, c.relforcerowsecurity,
               c.relreplident, pg_get_userbyid(c.relowner) AS owner, c.relacl::text AS acl,
               c.reloptions,
               CASE WHEN c.relkind IN ('v', 'm') THEN pg_get_viewdef(c.oid) END AS view_definition
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
        ORDER BY c.relname
    """,
    "column_access": """
        SELECT c.relname, a.attname, a.attacl::text AS acl
        FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND a.attnum > 0 AND NOT a.attisdropped
          AND a.attacl IS NOT NULL
        ORDER BY c.relname, a.attname
    """,
    "routine_access": """
        SELECT p.proname, pg_get_function_identity_arguments(p.oid) AS arguments,
               pg_get_userbyid(p.proowner) AS owner, p.proacl::text AS acl
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
        ORDER BY p.proname, arguments
    """,
    "type_access": """
        SELECT t.typname, pg_get_userbyid(t.typowner) AS owner, t.typacl::text AS acl
        FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
        WHERE n.nspname = 'public'
        ORDER BY t.typname
    """,
    "default_access": """
        SELECT coalesce(n.nspname, '') AS schema, pg_get_userbyid(d.defaclrole) AS owner,
               d.defaclobjtype, d.defaclacl::text AS acl
        FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace
        WHERE d.defaclnamespace = 0 OR n.nspname = 'public'
        ORDER BY schema, owner, d.defaclobjtype
    """,
    "row_policies": """
        SELECT c.relname, p.polname, p.polcmd, p.polpermissive,
               ARRAY(SELECT CASE WHEN role_oid = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(role_oid)::text END
                     FROM unnest(p.polroles) AS roles(role_oid) ORDER BY 1) AS roles,
               pg_get_expr(p.polqual, p.polrelid) AS using_expr,
               pg_get_expr(p.polwithcheck, p.polrelid) AS check_expr
        FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
        ORDER BY c.relname, p.polname
    """,
    "extensions": """
        SELECT e.extname, e.extversion, n.nspname, e.extrelocatable,
               pg_get_userbyid(e.extowner) AS owner
        FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
        ORDER BY e.extname
    """,
}


@dataclass(frozen=True)
class FixtureCatalog:
    kind: str
    server_version: int
    contract: dict[str, Any]


def capture_fixture(connection, kind: str) -> FixtureCatalog:
    """Capture only catalog metadata and the Alembic marker of one fixture."""
    target = _rows(connection, _TARGET)[0]
    allowed = _FIXTURES.get(kind)
    if (
        not allowed
        or not allowed.fullmatch(target["name"])
        or not target["socket_only"]
        or not _CLUSTER.fullmatch(target["cluster"])
        or not target["read_only"]
        or not target["repeatable"]
    ):
        raise ValueError("Expected a named private socket-only P7-T10 fixture in a read-only snapshot")
    revisions = _rows(connection, "SELECT version_num FROM public.alembic_version ORDER BY version_num")
    if revisions != [{"version_num": _REVISIONS[kind]}]:
        raise ValueError(f"{kind} fixture must have exactly revision {_REVISIONS[kind]}")
    if _rows(connection, "SELECT to_regnamespace('t101_hold') IS NOT NULL AS parked") != [{"parked": False}]:
        raise ValueError("Parked schedule storage is not a baseline reference")

    contract = _catalog(connection, "public")
    tables = set(contract["tables"])
    if _RETIRED & tables or not _REQUIRED <= tables:
        raise ValueError("Expected physically retired storage and canonical task tables")
    contract.update({name: _rows(connection, sql) for name, sql in _SECURITY.items()})
    return FixtureCatalog(kind, target["server_version"], contract)


def differing_categories(legacy: FixtureCatalog, initial: FixtureCatalog) -> tuple[str, ...]:
    """Return only metadata section names, never raw ACLs or catalog values."""
    if legacy.kind != "legacy" or initial.kind != "initial":
        raise ValueError("Expected legacy and initial fixtures in that order")
    if legacy.server_version != initial.server_version:
        raise ValueError("Use the same exact PostgreSQL version for both fixtures")
    missing = object()
    return tuple(
        name
        for name in sorted(legacy.contract.keys() | initial.contract.keys())
        if legacy.contract.get(name, missing) != initial.contract.get(name, missing)
    )
