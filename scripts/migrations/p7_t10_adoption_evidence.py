"""Read-only adoption preflight and retained-state evidence for P7-T10 fixtures.

There is deliberately no writer here. Repeatable read stabilizes table rows,
not sequence values, and a momentary session check does not block new clients.
Use SET LOCAL search_path TO pg_catalog, public before inspecting either fixture.
Run on offline disposable PostgreSQL only; a match is not adoption authority.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from scripts.migrations.p7_t10_catalog import (
    INITIAL_REVISION,
    LEGACY_REVISION,
    _CLUSTER,
    _FIXTURES,
    _rows,
    _TARGET,
    capture_fixture,
    differing_categories,
)

_RELATION = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_MAX_FIXTURE_ROWS = 10_000
_MIGRATION_TABLE = "alembic_version"
_REVISION_SQL = "SELECT version_num FROM public.alembic_version ORDER BY version_num"
_CLEAR_STATS = "SELECT pg_stat_clear_snapshot()"
_GUARD_SQL = """
SELECT current_setting('row_security') = 'off' AS row_security_off,
       NOT EXISTS (SELECT FROM pg_stat_activity WHERE datname = current_database()
                    AND pid <> pg_backend_pid() AND backend_type = 'client backend') AS alone
"""
_RELATIONS_SQL = """
SELECT c.relname AS name, c.relkind AS kind
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'S', 'm', 'f')
ORDER BY c.relname
"""


@dataclass(frozen=True)
class RetainedState:
    """Do not log row digests or sequence values; compare via changed_sections."""

    database: str
    cluster: str
    server_version: int
    revision: str
    tables: tuple[tuple[str, int, str], ...] = field(repr=False)
    sequences: tuple[tuple[str, int, bool], ...] = field(repr=False)


def _fixture_target(connection):
    target = _rows(connection, _TARGET)[0]
    if (
        not _FIXTURES["legacy"].fullmatch(target["name"])
        or not target["socket_only"]
        or not _CLUSTER.fullmatch(target["cluster"])
        or not target["read_only"]
        or not target["repeatable"]
        or not target["catalog_search_path"]
    ):
        raise ValueError("Expected the private socket-only legacy fixture in a read-only snapshot")
    return target


def _require_private_snapshot(connection):
    # Refresh transaction-local statistics only; this is not exclusion.
    _rows(connection, _CLEAR_STATS)
    if _rows(connection, _GUARD_SQL) != [{"row_security_off": True, "alone": True}]:
        raise ValueError("Expected an offline fixture with row_security=off and no other client backend")


def capture_retained_state(connection, *, revision: str) -> RetainedState:
    """Fingerprint bounded synthetic row multisets and actual sequence state.

    The caller owns a read-only repeatable-read transaction on the same
    offline fixture before/after. This helper never creates or mutates a
    connection and deliberately rejects an unknown revision or foreign table.
    """
    if revision not in {LEGACY_REVISION, INITIAL_REVISION}:
        raise ValueError("Unsupported adoption evidence revision")
    target = _fixture_target(connection)
    _require_private_snapshot(connection)
    if _rows(connection, _REVISION_SQL) != [{"version_num": revision}]:
        raise ValueError("Retained-state evidence revision does not match")
    tables = []
    sequences = []
    for row in _rows(connection, _RELATIONS_SQL):
        relation = row["name"]
        if relation == _MIGRATION_TABLE:
            continue
        if not _RELATION.fullmatch(relation) or row["kind"] == "f":
            raise ValueError("Unsupported fixture relation")
        if relation in {"agent_tasks", "agent_task_sources", "sources"}:
            raise ValueError("Retained-state evidence requires physically retired storage")
        if row["kind"] == "S":
            seq = _rows(connection, f'SELECT last_value, is_called FROM public."{relation}"')[0]
            sequences.append((relation, seq["last_value"], seq["is_called"]))
            continue
        # No row payload leaves PostgreSQL. Hashes sorted as a multiset retain
        # duplicates; ONLY avoids descending into any inherited child table.
        operand = "" if row["kind"] == "m" else "ONLY "
        state = _rows(
            connection,
            f"""
            SELECT count(*) AS n,
                   encode(sha256(convert_to(coalesce(string_agg(h, '' ORDER BY h COLLATE "C"), ''), 'UTF8')),
                          'hex') AS digest
            FROM (
                SELECT encode(sha256(convert_to(to_jsonb(t)::text, 'UTF8')), 'hex') AS h
                FROM {operand}public."{relation}" t LIMIT {_MAX_FIXTURE_ROWS + 1}
            ) AS hashes
            """,
        )[0]
        if state["n"] > _MAX_FIXTURE_ROWS:
            raise ValueError("Expected a bounded synthetic fixture")
        tables.append((relation, state["n"], state["digest"]))
    _require_private_snapshot(connection)
    return RetainedState(
        target["name"], target["cluster"], target["server_version"], revision, tuple(tables), tuple(sequences)
    )


def preflight_fixture_adoption(legacy_connection, initial_connection) -> RetainedState:
    """Compare structural contract before collecting any synthetic row evidence."""
    _fixture_target(legacy_connection)
    _require_private_snapshot(legacy_connection)
    legacy = capture_fixture(legacy_connection, "legacy")
    initial = capture_fixture(initial_connection, "initial")
    changed = differing_categories(legacy, initial)
    if changed:
        raise ValueError("Initial catalog differs: " + ", ".join(changed))
    return capture_retained_state(legacy_connection, revision=LEGACY_REVISION)


def changed_sections(before: RetainedState, after: RetainedState) -> tuple[str, ...]:
    """Compare only logical row multisets and sequence state without exposing values.

    This is not a byte-for-byte physical comparison. It does not attest to
    server identity or unchanged schema/security. Rehearsal must separately
    pin the actual cluster, compare canonical catalogs, and check typed values
    whose representation must survive the restore.
    """
    if (
        before.database != after.database
        or before.cluster != after.cluster
        or before.server_version != after.server_version
        or before.revision != LEGACY_REVISION
        or after.revision != INITIAL_REVISION
    ):
        raise ValueError("Expected the same fixture at 0191 then baseline_0191")
    return tuple(name for name in ("tables", "sequences") if getattr(before, name) != getattr(after, name))
