#!/usr/bin/env bash
# Owner-local T48 only. Never provisions, migrates, resets or connects to production.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
: "${T48_ISOLATED_PG:?Set T48_ISOLATED_PG=1 only for an exclusively held local PostgreSQL copy with no public access}"
[[ "$T48_ISOLATED_PG" == 1 ]] || { echo "Refusing an unconfirmed target." >&2; exit 2; }
: "${TEST_POSTGRES_URL:?Export the isolated local test database DSN (not a working database DSN)}"
[[ -x .venv/bin/python ]] || { echo "Prepare the project .venv first." >&2; exit 2; }
[[ -z "$(git status --porcelain)" ]] || { echo "Use a clean dedicated worktree at the acceptance SHA." >&2; exit 2; }
export DB_TEST_SCHEMA=test_schema
export PYTHONDONTWRITEBYTECODE=1
# Migration-head inspection can import application Settings before pytest.
# Always supply a synthetic working configuration, never the checkout's real
# secret or database. The root conftest redirects only to TEST_POSTGRES_URL.
export POSTGRES_URL='postgresql+asyncpg://fixture:fixture@127.0.0.1:1/not_a_database'
export DB_SCHEMA=public
export SECRET_KEY='fixture-t48-local-pg-not-a-real-secret'
echo "T48 commit $(git rev-parse HEAD), tree $(git rev-parse HEAD^{tree})"
report="$(mktemp -d -t p23-t48-pg.XXXXXXXX)"
echo "Aggregate before/after evidence: $report"

snapshot_counts() {
    .venv/bin/python - "$1" <<'PY'
import json
import os
import sys
from pathlib import Path

import psycopg2
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg2 import sql
from psycopg2.extensions import parse_dsn

from scripts.ci.schema_inventory import libpq_dsn

dsn = libpq_dsn(os.environ["TEST_POSTGRES_URL"])
parsed = parse_dsn(dsn)
host = parsed.get("host", os.environ.get("PGHOST", ""))
hostaddr = parsed.get("hostaddr", os.environ.get("PGHOSTADDR", ""))
if "," in host or "," in hostaddr or (
    host and host not in {"localhost", "127.0.0.1", "::1"} and not host.startswith("/")
) or (hostaddr and hostaddr not in {"127.0.0.1", "::1"}):
    raise SystemExit("Refusing a non-local or multi-host PostgreSQL DSN")
if parsed.get("service") or os.environ.get("PGSERVICE"):
    raise SystemExit("Use an explicit local host/socket instead of an unverified libpq service")
heads = set(ScriptDirectory.from_config(Config("alembic.ini")).get_heads())
with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
    cur.execute("SET TRANSACTION READ ONLY")
    cur.execute(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
    )
    if any(cur.fetchone()):
        raise SystemExit("Refusing a superuser or BYPASSRLS role")
    cur.execute(
        "SELECT COALESCE(bool_or(has_schema_privilege(current_user, oid, 'USAGE')), false) "
        "FROM pg_namespace WHERE nspname='public'"
    )
    if cur.fetchone()[0]:
        raise SystemExit("Refusing a role with public schema USAGE")
    cur.execute("SELECT has_schema_privilege(current_user, 'test_schema', 'USAGE')")
    if not cur.fetchone()[0]:
        raise SystemExit("The isolated role has no test_schema access")
    cur.execute("SELECT pg_is_in_recovery(), current_setting('server_version_num')")
    is_replica, version = cur.fetchone()
    if is_replica or int(version) < 160000:
        raise SystemExit("Use the isolated PostgreSQL 16+ primary")
    cur.execute("SELECT version_num FROM test_schema.alembic_version")
    actual = {str(row[0]) for row in cur.fetchall()}
    if actual != heads:
        raise SystemExit(f"Isolated schema revision {sorted(actual)} differs from checkout head {sorted(heads)}")
    counts = {"alembic_heads": sorted(actual), "server_version_num": version}
    for table in (
        "users", "tenants", "tenant_users", "workspace_connections",
        "workspace_connection_secrets", "action_audit_events", "provider_rate_budgets"
    ):
        cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier("test_schema", table)))
        counts[table] = cur.fetchone()[0]
Path(sys.argv[1]).write_text(json.dumps(counts, sort_keys=True, indent=2) + "\n")
print("Verified local explicit DSN, PG16+, restricted role without public USAGE, exact test_schema head.")
PY
}

snapshot_counts "$report/before-rows.json"
.venv/bin/python scripts/ci/schema_inventory.py test_schema "$report/before-schema.json"

# The root conftest redirects the synthetic working connection to the
# explicitly provided isolated TEST_POSTGRES_URL and test_schema.
set +e
.venv/bin/python -m pytest tests/files/test_p23_t48_yandex_picker_db.py \
    -p no:cacheprovider -o addopts='' -q --tb=short --no-header
test_status=$?
snapshot_counts "$report/after-rows.json"
rows_status=$?
.venv/bin/python scripts/ci/schema_inventory.py test_schema "$report/after-schema.json"
snapshot_status=$?
.venv/bin/python scripts/ci/schema_inventory.py test_schema --diff "$report/before-schema.json"
schema_status=$?
cmp -s "$report/before-rows.json" "$report/after-rows.json"
counts_status=$?
set -e
if (( test_status || rows_status || snapshot_status || schema_status || counts_status )); then
    echo "T48 local acceptance NOT PASS: pytest=$test_status rows=$rows_status schema=$schema_status counts=$counts_status. Inspect $report." >&2
    exit 1
fi
echo "T48 local PostgreSQL acceptance PASS: fixture cleanup and schema/aggregate inventory unchanged."
