"""Read-only schema-contract comparison for the P7-T10 disposable reference pair.

This is a verification helper, not an installer or an adoption command. Call
with two already-open, read-only REPEATABLE READ transactions on disposable
PostgreSQL clusters. It never reads application rows, executes DDL, or stamps
a database. Set the local search path to pg_catalog, public on both snapshots.
It checks the five named T101 null seals but is not a substitute
for runtime fence validation or before/after adoption evidence.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from scripts.migrations.q14_compare_schemas import _catalog, _norm_check, _rows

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
# These names are part of the runtime check in app/tasks/maintenance.py,
# not cosmetic labels. The name and validated expression must both survive.
_REQUIRED_SEALS = {
    ("jobs", "t101_jobs_without_schedules"): "(agent_task_id IS NULL)",
    ("social_sources", "t101_no_owner"): "(owner_task_id IS NULL)",
    ("bot_actions", "t101_no_action"): "(agent_task_id IS NULL)",
    ("digest_runs", "t101_no_run"): "(agent_task_id IS NULL)",
    ("digest_subscriptions", "t101_no_subscription"): "(schedule_id IS NULL)",
}

# PostgreSQL 16.2 deparses these independently checked restore pairs with
# the unbounded varchar[] -> text[] cast either on the array or each literal.
# Keep the list, comparison, operand, suffix and object identity unchanged.
_CHECK_ALL = {
    ("outbox_messages", "ck_outbox_message_approval"): ("approved", "claimed", "sent", "uncertain_delivery"),
    ("outbox_targets", "ck_outbox_attempt_state"): ("claimed", "sent", "uncertain_delivery"),
}
_INDEX_ANY = {
    ("llm_dispatch_reservation_states", "ix_llm_dispatch_reservation_states_reconcile"): (
        "reserved",
        "dispatched",
        "unresolved",
    ),
    ("task_runs", "uq_task_run_active"): ("pending", "running"),
    ("telegram_login_attempts", "uq_telegram_login_pending_owner"): ("processing", "code", "password"),
}

_TARGET = """
SELECT pg_catalog.current_database() AS name,
       pg_catalog.inet_server_addr() IS NULL AND pg_catalog.current_setting('listen_addresses') = '' AS socket_only,
       pg_catalog.current_setting('cluster_name') AS cluster,
       pg_catalog.current_setting('transaction_read_only') = 'on' AS read_only,
       pg_catalog.current_setting('transaction_isolation') = 'repeatable read' AS repeatable,
       pg_catalog.current_setting('server_version_num')::integer AS server_version,
       pg_catalog.current_schemas(true) = ARRAY['pg_catalog', 'public']::pg_catalog.name[] AS catalog_search_path
"""

# Q-14 covers semantic constraints, indexes, enums, sequences, functions and
# triggers. Compare additional metadata it did not need, including raw ACLs
# (NULL, empty and explicit grants remain distinct), RLS, and view definitions.
_SECURITY = {
    "named_constraints": """
        SELECT c.relname AS relation, d.typname AS domain, k.conname AS name, k.contype AS kind,
               k.convalidated AS validated, k.condeferrable, k.condeferred, k.connoinherit,
               pg_get_constraintdef(k.oid, true) AS definition,
               CASE WHEN k.contype = 'c' AND k.conrelid <> 0
                    THEN pg_get_expr(k.conbin, k.conrelid) END AS check_expression
        FROM pg_constraint k JOIN pg_namespace n ON n.oid = k.connamespace
        LEFT JOIN pg_class c ON c.oid = k.conrelid
        LEFT JOIN pg_type d ON d.oid = k.contypid
        WHERE n.nspname = 'public'
        ORDER BY c.relname, d.typname, k.conname, k.contype
    """,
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


def _reviewed_array(sql: str, operator: str, values: tuple[str, ...]) -> str:
    """Normalize the exact audited cast movement, not arbitrary arrays or operators."""
    literals = [f"'{value}'" for value in values]
    members = [re.escape(literal) + r"::character varying" for literal in literals]
    outer = r"ARRAY\[" + r"\s*,\s*".join(members) + r"\]::text\[\]"
    inner = r"ARRAY\[" + r"\s*,\s*".join(member + r"::text" for member in members) + r"\]"
    pattern = re.compile(r"(" + re.escape(operator) + r"\s*\(\s*)(?:" + outer + "|" + inner + r")(?=\s*\))")
    canonical = "ARRAY[" + ",".join(literal + "::text" for literal in literals) + "]"
    return pattern.sub(lambda match: match[1] + canonical, sql)


def _canonicalize_expressions(contract: dict[str, Any], named: list[dict[str, Any]]) -> None:
    """Retain exact catalog metadata; canonically deparse only proven casts."""
    for table, constraints in contract["constraints"].items():
        for constraint in constraints:
            for (relation, _name), literals in _CHECK_ALL.items():
                if table == relation and constraint.get("expression") is not None:
                    constraint["expression"] = _reviewed_array(constraint["expression"], "<> ALL", literals)
        # Q-14 enumerates these by PostgreSQL OID within each type; creation
        # order is immaterial, and the separately checked names remain exact.
        constraints.sort(key=lambda item: json.dumps(item, sort_keys=True))
    for table, indexes in contract["indexes"].items():
        for index in indexes:
            literals = _INDEX_ANY.get((table, index["name"]))
            if literals and index["predicate"] is not None:
                index["predicate"] = _reviewed_array(index["predicate"], "= ANY", literals)
    for row in named:
        if row["kind"] == "c":
            definition = _norm_check(row["definition"], "public")
            literals = _CHECK_ALL.get((row["relation"], row["name"]))
            row["definition"] = _reviewed_array(definition, "<> ALL", literals) if literals else definition
        # The authoritative pretty definition above includes the expression.
        # The raw expression is used only to verify the T101 seals separately.
        row.pop("check_expression")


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
        or not target["catalog_search_path"]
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
    supplemental = {name: _rows(connection, sql) for name, sql in _SECURITY.items()}
    validated_checks = {
        (row["relation"], row["name"]): row["check_expression"]
        for row in supplemental["named_constraints"]
        if row["kind"] == "c" and row["validated"]
    }
    if any(validated_checks.get(seal) != expr for seal, expr in _REQUIRED_SEALS.items()):
        raise ValueError("Missing or changed named T101 schedule retirement check")
    _canonicalize_expressions(contract, supplemental["named_constraints"])
    contract.update(supplemental)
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
