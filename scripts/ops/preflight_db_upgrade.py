"""Read-only PostgreSQL route diagnostic for one explicitly selected installation.

Does not infer deployed image, verify a restore, or authorize any write.
Two guard queries mirror the catalog-only portions of T101's check_guards
and _contracted_storage; startup and fixture rehearsal remain separate.
"""

from __future__ import annotations

import argparse
import ast
import configparser
import ipaddress
import json
import os
import re
import subprocess
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_DB_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,62}")
_SCHEMA = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")
_SERVICE = re.compile(r"[A-Za-z0-9_.-]{1,63}")
_BUILD = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64}|sha256:[a-f0-9]{64})")
_REVISION = re.compile(r"[A-Za-z0-9_]{1,32}")
_OLD_NUMBER = re.compile(r"[0-9]{4}")
_TLS_FIELDS = {
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "sslcrl": "PGSSLCRL",
    "sslcrldir": "PGSSLCRLDIR",
    "passfile": "PGPASSFILE",
}
_ALLOWED_SERVICE_FIELDS = {"host", "port", "dbname", "user"} | _TLS_FIELDS.keys()
_TABLES = ("sources", "social_sources", "agent_tasks", "agent_task_sources", "tasks", "task_notes")
_FENCES = r"""fences AS (
SELECT CASE WHEN count(*) = 6 AND
    to_regclass(format('%I.agent_task_sources', CAST(:'target_schema' AS text))) IS NULL
    THEN 0 ELSE count(*) END
FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
JOIN pg_namespace n ON n.oid=c.relnamespace
JOIN pg_proc p ON p.oid=t.tgfoid AND p.pronamespace=n.oid
WHERE n.nspname=:'target_schema'
AND t.tgenabled IN ('O','A') AND current_setting('session_replication_role')='origin'
AND t.tgqual IS NULL AND t.tgnargs = 0
AND (t.tgname,c.relname,p.proname,t.tgtype,
     array_to_string(ARRAY(
       SELECT a.attname FROM unnest(t.tgattr) WITH ORDINALITY AS u(num, pos)
       JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=u.num ORDER BY u.pos
     ), ',')) IN (
  ('maintenance_admission_fence','jobs','fence_maintenance_schedule',23,'agent_task_id,status'),
  ('maintenance_legacy_fence','agent_tasks','fence_maintenance_schedule',27,''),
  ('maintenance_shadow_fence','agent_tasks','block_maintenance_shadow',23,'tenant_id,name'),
  ('maintenance_consents_validate','maintenance_consents','check_maintenance_consent',7,''),
  ('maintenance_consents_immutable','maintenance_consents','reject_maintenance_consents_mutation',27,''),
  ('maintenance_consents_no_truncate','maintenance_consents','reject_maintenance_consents_mutation',34,''))
), contraction AS (
WITH local_tables AS (
    SELECT oid, relname, relnamespace FROM pg_class WHERE relnamespace = pg_catalog.to_regnamespace(:'target_schema')
)
SELECT NOT EXISTS (SELECT FROM local_tables WHERE relname IN ('agent_tasks','agent_task_sources'))
  AND NOT EXISTS (
    SELECT FROM pg_constraint k WHERE k.contype = 'f'
    AND ((k.conrelid IN (SELECT oid FROM local_tables) AND k.conname IN (
            'fk_jobs_agent_task', 'fk_sources_owner_task_id', 'fk_bot_actions_agent_task_id',
            'fk_digest_runs_agent_task', 'digest_subscriptions_schedule_id_fkey'))
      OR (k.confrelid IN (SELECT oid FROM local_tables) AND k.conname IN (
            'fk_agent_tasks_agent_scenario', 'schedules_tenant_id_fkey', 'agent_task_sources_source_id_fkey')))
  )
  AND NOT EXISTS (
    SELECT FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
    WHERE p.pronamespace = pg_catalog.to_regnamespace(:'target_schema')
      AND t.tgname IN ('maintenance_legacy_fence', 'maintenance_shadow_fence', 'guard_task_source_binding')
  )
  AND 5 = (
    SELECT count(*) FROM pg_constraint k JOIN local_tables c ON c.oid = k.conrelid
    WHERE k.contype = 'c' AND k.convalidated
      AND (c.relname, k.conname, pg_get_expr(k.conbin, k.conrelid)) IN (
        ('jobs', 't101_jobs_without_schedules', '(agent_task_id IS NULL)'),
        ('social_sources', 't101_no_owner', '(owner_task_id IS NULL)'),
        ('bot_actions', 't101_no_action', '(agent_task_id IS NULL)'),
        ('digest_runs', 't101_no_run', '(agent_task_id IS NULL)'),
        ('digest_subscriptions', 't101_no_subscription', '(schedule_id IS NULL)'))
  )
  AND 5 = (
    SELECT count(*) FROM pg_trigger t JOIN local_tables c ON c.oid = t.tgrelid
    JOIN pg_proc p ON p.oid = t.tgfoid AND p.pronamespace = c.relnamespace
    WHERE t.tgenabled IN ('O','A') AND t.tgnargs = 0
      AND (c.relname <> 'social_sources' OR t.tgattr::text = (
        SELECT attnum::text FROM pg_attribute
        WHERE attrelid = c.oid AND attname = 'owner_task_id' AND NOT attisdropped))
      AND (c.relname, t.tgname, p.proname, t.tgtype,
           coalesce(substring(pg_get_triggerdef(t.oid) FROM ' WHEN (.+) EXECUTE FUNCTION'), '')) IN (
        ('social_sources','a_t101_retired','t101_refuse_legacy',23,'((new.owner_task_id IS NOT NULL))'),
        ('task_billing_payers','a_t101_retired','t101_refuse_legacy',7,''),
        ('llm_dispatch_receipts','a_t101_retired','t101_refuse_legacy',7,'((new.agent_task_id IS NOT NULL))'),
        ('personal_llm_dispatches','a_t101_retired','t101_refuse_legacy',7,'((new.agent_task_id IS NOT NULL))'),
        ('personal_llm_dispatches','b_t101_receipt','t101_check_receipt',7,''))
  )
)"""
PUBLIC_FENCES = (
    "WITH "
    + _FENCES.replace(":'target_schema'", "'public'")
    + " SELECT (SELECT * FROM fences) = 4 AND (SELECT * FROM contraction)"
)
_SQL = (
    r"""
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '3500ms';
SET LOCAL lock_timeout = '500ms';
SET LOCAL idle_in_transaction_session_timeout = '5000ms';
SET LOCAL search_path = pg_catalog;
SET LOCAL row_security = off;
SELECT current_database() = :'expected_database' AS target_matches \gset
\if :target_matches
WITH objects AS (
    SELECT c.*
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = :'target_schema'
)
SELECT
    EXISTS (SELECT FROM objects c JOIN pg_attribute a ON a.attrelid = c.oid
            WHERE c.relname = 'alembic_version' AND c.relkind = 'r' AND c.relpersistence = 'p'
              AND NOT c.relrowsecurity AND NOT c.relforcerowsecurity
              AND a.attname = 'version_num' AND NOT a.attisdropped AND a.attnum > 0
              AND a.atttypid = 'pg_catalog.varchar'::regtype AND a.atttypmod = 36
              AND has_table_privilege(c.oid, 'SELECT')) AS marker_readable,
    EXISTS (SELECT FROM objects c JOIN pg_attribute a ON a.attrelid = c.oid
            WHERE c.relname = 'agent_tasks' AND c.relkind = 'r' AND NOT c.relrowsecurity
              AND NOT c.relforcerowsecurity AND a.attname = 'is_active'
              AND NOT a.attisdropped AND a.attnum > 0 AND a.atttypid = 'pg_catalog.bool'::regtype
              AND has_table_privilege(c.oid, 'SELECT')) AS schedules_readable,
    EXISTS (SELECT FROM objects c
            WHERE c.relname = 'agent_task_sources' AND c.relkind = 'r' AND NOT c.relrowsecurity
              AND NOT c.relforcerowsecurity AND has_table_privilege(c.oid, 'SELECT')) AS links_readable
\gset
\set marker_rows '[]'
\set legacy_rows 'null'
\set active_legacy_rows 'null'
\set legacy_links 'null'
\if :marker_readable
SELECT coalesce(jsonb_agg(version_num), '[]'::jsonb) AS marker_rows
FROM (SELECT version_num FROM ONLY :"target_schema".alembic_version LIMIT 2) AS selected \gset
\endif
\if :schedules_readable
SELECT count(*) AS legacy_rows, count(*) FILTER (WHERE is_active IS TRUE) AS active_legacy_rows
FROM (SELECT is_active FROM ONLY :"target_schema".agent_tasks LIMIT 21) AS selected \gset
\endif
\if :links_readable
SELECT EXISTS (
    SELECT FROM ONLY :"target_schema".agent_task_sources
)::text AS legacy_links \gset
\endif
WITH objects AS (
    SELECT c.relname, c.relkind
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = :'target_schema'
), """
    + _FENCES
    + r""", present AS (
    SELECT coalesce(jsonb_object_agg(relname, TRUE), '{}'::jsonb) AS tables
    FROM objects
    WHERE relkind IN ('r', 'p')
      AND relname IN ('sources','social_sources','agent_tasks','agent_task_sources','tasks','task_notes')
)
SELECT jsonb_build_object(
    'target_matches', TRUE,
    'pg_major', current_setting('server_version_num')::integer / 10000,
    'schema_exists', to_regnamespace(:'target_schema') IS NOT NULL,
    'marker_present', EXISTS (SELECT FROM objects WHERE relname = 'alembic_version'),
    'marker_readable', :'marker_readable'::boolean,
    'marker_rows', :'marker_rows'::jsonb,
    'other_marker_schema_count', (
        SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relname = 'alembic_version' AND c.relkind = 'r' AND n.nspname <> :'target_schema'
    ),
    'tables', (SELECT tables FROM present),
    'parked_storage', to_regnamespace('t101_hold') IS NOT NULL,
    'contracted_fences', (SELECT * FROM fences) = 4 AND (SELECT * FROM contraction),
    'legacy_rows', :'legacy_rows'::jsonb,
    'active_legacy_rows', :'active_legacy_rows'::jsonb,
    'legacy_links', :'legacy_links'::jsonb
);
\else
SELECT jsonb_build_object('target_matches', FALSE);
\endif
ROLLBACK;
"""
)


class DiagnosticError(Exception):
    """A fixed public error code, never raw psql or service parser output."""


class SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid arguments. Use --help.\n")


def _one_host(host: str) -> bool:
    if os.path.isabs(host):
        return "," not in host and "\x00" not in host
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9.])?", host) is not None


def _service_config(service: str, service_file: Path, database: str) -> dict[str, str]:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        if not service_file.is_file():
            raise DiagnosticError("service_unavailable")
        with service_file.open("rb") as stream:
            source = stream.read(65_537)
        if len(source) > 65_536:
            raise DiagnosticError("service_unavailable")
        parser.read_string(source.decode("utf-8"))
        if parser.defaults() or service == parser.default_section or service not in parser:
            raise DiagnosticError("service_not_explicit")
        entry = dict(parser[service])
    except (OSError, UnicodeError, configparser.Error):
        raise DiagnosticError("service_unavailable") from None
    if (
        set(entry) - _ALLOWED_SERVICE_FIELDS
        or not {"host", "port", "dbname", "user"} <= entry.keys()
        or any("\n" in value or "\r" in value or "\x00" in value for value in entry.values())
    ):
        raise DiagnosticError("service_not_explicit")
    if (
        entry["dbname"] != database
        or not _one_host(entry["host"])
        or not re.fullmatch(r"[0-9]{1,5}", entry["port"])
        or not 0 < int(entry["port"]) <= 65535
        or not _DB_NAME.fullmatch(entry["user"])
    ):
        raise DiagnosticError("service_target_mismatch")
    if not os.path.isabs(entry["host"]) and entry.get("sslmode") != "verify-full":
        raise DiagnosticError("service_tcp_tls_required")
    return entry


def _psql_environment(entry: dict[str, str]) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("PG", "PSQL"))}
    env.update(
        PGHOST=entry["host"],
        PGPORT=entry["port"],
        PGUSER=entry["user"],
        PGCONNECT_TIMEOUT="4",
        PGAPPNAME="p7t10-upgrade-preflight",
        PGCLIENTENCODING="UTF8",
        PGGSSENCMODE="disable",
    )
    for source, target in _TLS_FIELDS.items():
        if source in entry:
            env[target] = entry[source]
    return env


def _inspect(entry: dict[str, str], database: str, schema: str) -> dict:
    # Both command-line selectors use a fixed plain-identifier grammar, not
    # arbitrary connection strings. No psql rc, pager or password prompt.
    cmd = [
        "psql",
        "-X",
        "-w",
        "-qAt",
        "-P",
        "pager=off",
        "--set=ON_ERROR_STOP=1",
        "--dbname",
        database,
        "--set",
        f"target_schema={schema}",
        "--set",
        f"expected_database={database}",
    ]
    try:
        result = subprocess.run(
            cmd,
            input=_SQL,
            text=True,
            encoding="utf-8",
            env=_psql_environment(entry),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=12,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        raise DiagnosticError("connection_or_probe_failed") from None
    if result.returncode != 0 or len(result.stdout) > 4096:
        raise DiagnosticError("connection_or_probe_failed")
    try:
        parsed = json.loads(result.stdout)
    except (json.JSONDecodeError, UnicodeError):
        raise DiagnosticError("unrecognized_probe_result") from None
    if not isinstance(parsed, dict) or type(parsed.get("target_matches")) is not bool:
        raise DiagnosticError("unrecognized_probe_result")
    return parsed


def _lineage() -> set[str]:
    # Frozen identifiers from 59677ed1e. Never load historical DDL to diagnose a marker.
    return set(
        """0119 0120 0121 0122 0123 0124 0125 0126 0127 0128 0129 0130 0131 0132 0133 0134 0135 0136 0138 0139 0140 0141 0142 0143 0144 0145 0146 0147 0148 0149 0150 0151 0152 0153 0154 0155 0156 0157 0158 0159 0160 0161 0162 0163 0164 0165 0166 0167 0168 0169 0170 0171 0172 0173 0174 0175 0176 0177 0178 0179 0180 0181 0182 0183 0184 0185 0186 0187 0188 0189 0190 0191 baseline_0118 p12t12_catalog p12t12_s1_lifecycle p12t14_accounts p12t14_tg_login p12t14_tg_recovery p12t14_tg_retention p12t14_tg_runtime p12t15_policy_audit p17t01_workspace_hosts p17t03_onec_history p17t08_onec_history_status p21t13_catalog_storage p21t14_rate_limits p22t06_legacy_identity p22t28_disk_folder_binding p22t75_crm_binding_kind p22t75_crm_contacts_template p22t75_crm_r2_templates p22t75_crm_task_type p8t51_job_type_width""".split()
    )


def release_chain(directory: Path = _ROOT / "migrations" / "current") -> list[str]:
    """Read the release graph without importing application code or secrets."""
    children = {}
    try:
        for path in directory.glob("*.py"):
            fields = {}
            for node in ast.parse(path.read_text(encoding="utf-8")).body:
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                        if isinstance(target, ast.Name) and target.id in {"revision", "down_revision", "depends_on"}:
                            fields[target.id] = ast.literal_eval(node.value)
            if not fields:
                continue
            key, parent = fields["revision"], fields["down_revision"]
            if not _REVISION.fullmatch(key) or parent in children or fields.get("depends_on") is not None:
                raise ValueError
            children[parent] = key
        chain = [children.pop(None)]
        if chain[0] != "baseline_0191":
            raise ValueError
        while children:
            key = children.pop(chain[-1])
            if key in chain or key in _lineage():
                raise ValueError
            chain.append(key)
        return chain
    except (OSError, SyntaxError, TypeError, ValueError, KeyError, RecursionError):
        raise DiagnosticError("release_graph_unavailable") from None


def _count(value, *, maximum: int | None = None):
    if type(value) is int and value >= 0 and (maximum is None or value <= maximum):
        return value
    return None


def classify(result: dict, *, schema: str, deployed_ref: str | None, known: set[str]) -> dict:
    """Return only whitelisted metadata, never a raw unknown marker or psql output."""
    report = {"schema": schema, "build_ref_supplied": deployed_ref, "read_only": True}

    def finish(status, route, note, *, hold=True):
        return report | {"status": status, "route": route, "note": note, "hold": hold}

    if result.get("target_matches") is not True:
        return finish("HOLD_TARGET_MISMATCH", None, "Connected database did not match the requested name.")
    flags = ("schema_exists", "marker_present", "marker_readable", "parked_storage", "contracted_fences")
    if any(type(result.get(name)) is not bool for name in flags):
        raise DiagnosticError("unrecognized_probe_result")
    marker_rows = result.get("marker_rows")
    if (
        not isinstance(marker_rows, list)
        or len(marker_rows) > 2
        or any(not isinstance(row, (str, type(None))) for row in marker_rows)
    ):
        raise DiagnosticError("unrecognized_probe_result")
    raw = marker_rows[0] if len(marker_rows) == 1 and isinstance(marker_rows[0], str) else None
    chain = release_chain()
    recognizable = raw in known or raw in chain or (raw and _OLD_NUMBER.fullmatch(raw))
    reported_revision = raw if recognizable else None
    tables = result.get("tables")
    if (
        not isinstance(tables, dict)
        or set(tables) - set(_TABLES)
        or any(type(value) is not bool for value in tables.values())
    ):
        raise DiagnosticError("unrecognized_probe_result")
    present = {name: tables.get(name) is True for name in _TABLES}
    major = _count(result.get("pg_major"))
    other_markers = _count(result.get("other_marker_schema_count"))
    legacy_rows = _count(result.get("legacy_rows"), maximum=21)
    active_rows = _count(result.get("active_legacy_rows"), maximum=21)
    link_value = result.get("legacy_links")
    linked = link_value if type(link_value) is bool else None
    parked = result.get("parked_storage") is True
    fences = result.get("contracted_fences") is True
    report.update(
        pg_major=major,
        revision=reported_revision,
        marker_rows_capped=len(marker_rows),
        other_marker_schema_count=other_markers,
        tables=present,
        parked_storage=parked,
        t101_catalog_fences=fences,
        legacy_rows_capped_at_21=legacy_rows,
        active_legacy_rows_in_scan=active_rows,
        legacy_links_present=linked,
    )
    if result.get("schema_exists") is not True:
        return finish("HOLD_SCHEMA_MISSING", None, "No catalog matching the selected schema.")
    if result.get("marker_present") is not True:
        if other_markers:
            return finish("HOLD_FOREIGN_MARKER", None, "Only other schemas have Alembic marker tables.")
        return finish("HOLD_MARKER_MISSING", None, "No Alembic marker on the selected schema; do not infer empty.")
    if result.get("marker_readable") is not True:
        return finish("HOLD_MARKER_UNSAFE", None, "Marker table shape or read permission could not be verified.")
    if len(marker_rows) != 1:
        return finish("HOLD_MARKER_CARDINALITY", None, "Expected exactly one selected-schema migration marker.")
    if raw not in chain and raw and _OLD_NUMBER.fullmatch(raw) and int(raw) <= 118:
        return finish("HOLD_PRE_Q14", None, "Identify the historical graph and separately review the Q-14 bridge.")
    old = present["agent_tasks"] or present["agent_task_sources"]
    contracted = (
        not old and not parked and not present["sources"] and present["social_sources"] and present["tasks"] and fences
    )
    if raw in chain:
        if major not in (15, 16) or not contracted or not present["task_notes"]:
            return finish(
                "HOLD_INITIAL_CONTRACT", None, "Initial marker does not match supported PostgreSQL catalog signals."
            )
        if raw != chain[-1]:
            return finish("REHEARSE_RELEASE", "INITIAL", "Rehearse pending release migrations.", hold=False)
        return finish("INITIAL_PROFILE_ONLY", "INITIAL", "Release marker is current.", hold=False)
    if raw and _OLD_NUMBER.fullmatch(raw) and int(raw) >= 190 and not contracted:
        return finish("HOLD_LATE_UNCONTRACTED", None, "Marker is beyond retirement but T101 fences are not witnessed.")
    if raw not in known:
        return finish("HOLD_UNKNOWN_REVISION", None, "Do not guess, stamp or reset an unknown revision.")
    if major not in {15, 16}:
        return finish("HOLD_PG_MAJOR", None, "Choose a separately verified PostgreSQL version for rehearsal.")
    if raw not in {"0188", "0189", "0190", "0191"}:
        if (
            parked
            or present["social_sources"]
            or present["task_notes"]
            or not (present["agent_tasks"] and present["agent_task_sources"])
        ):
            return finish("HOLD_MIXED_CONTRACT", None, "Historical marker and observed storage do not agree.")
        return finish(
            "REHEARSE_TO_0188", "HISTORICAL", "Restore a copy and review its known graph to 0188 only.", hold=False
        )
    if raw in {"0188", "0189"}:
        if raw == "0189" and contracted and not present["task_notes"]:
            return finish(
                "REHEARSE_0190_0191",
                "HISTORICAL",
                "Rehearse notes then the label update on a restore.",
                hold=False,
            )
        expected_sources = "sources" if raw == "0188" else "social_sources"
        other_sources = "social_sources" if raw == "0188" else "sources"
        if (
            parked
            or present["task_notes"]
            or not (present["agent_tasks"] and present["agent_task_sources"])
            or not present[expected_sources]
            or present[other_sources]
            or not present["tasks"]
        ):
            return finish("HOLD_MIXED_CONTRACT", None, "Historical marker and observed storage do not agree.")
        if legacy_rows is None or active_rows is None or linked is None:
            return finish("HOLD_MAPPING_UNOBSERVED", None, "Schedule/link read privileges or shape are insufficient.")
        if legacy_rows not in {0, 20} or active_rows != 0 or linked:
            return finish(
                "HOLD_UNREVIEWED_MAPPING", None, "This schedule footprint cannot match the reviewed retirement path."
            )
        return finish(
            "REHEARSE_T101_RETIREMENT",
            "HISTORICAL",
            "Only the capped footprint matches. Owner, execution history and exact dispositions remain unverified.",
            hold=False,
        )
    if not present["task_notes"]:
        return finish("HOLD_MIXED_CONTRACT", None, "Expected the task-notes relation for this marker.")
    if raw == "0190":
        return finish("REHEARSE_0191", "HISTORICAL", "Review the 0191 label change on a restore.", hold=False)
    return finish(
        "HISTORICAL_0191", "HISTORICAL", "Rehearse adoption and pending migrations on a private restore.", hold=False
    )


def main(argv: list[str] | None = None) -> int:
    parser = SafeArgumentParser(
        description=__doc__.split("\n", 1)[0],
        epilog=(
            "Example: python3 scripts/ops/preflight_db_upgrade.py --service partner-test "
            "--database example --schema public. "
            "Exit: 0 classified (not apply approval), 2 hold/usage, 1 probe failure."
        ),
    )
    parser.add_argument("--service", required=True)
    parser.add_argument("--service-file", type=Path, default=Path.home() / ".pg_service.conf")
    parser.add_argument("--database", required=True)
    parser.add_argument("--schema", required=True)
    parser.add_argument("--build-ref")
    args = parser.parse_args(argv)
    if (
        not _SERVICE.fullmatch(args.service)
        or not _DB_NAME.fullmatch(args.database)
        or not _SCHEMA.fullmatch(args.schema)
        or args.schema.lower().startswith("pg_")
        or args.schema.lower() == "information_schema"
        or (args.build_ref is not None and not _BUILD.fullmatch(args.build_ref))
    ):
        parser.error("invalid selector")
    try:
        entry = _service_config(args.service, args.service_file, args.database)
        known = _lineage()
        observed = _inspect(entry, args.database, args.schema)
        report = classify(observed, schema=args.schema, deployed_ref=args.build_ref, known=known)
    except DiagnosticError as error:
        print(json.dumps({"status": "PROBE_FAILED", "reason": str(error), "read_only": True}))
        return 1
    except KeyboardInterrupt:
        print(json.dumps({"status": "PROBE_FAILED", "reason": "interrupted", "read_only": True}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 2 if report["hold"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
