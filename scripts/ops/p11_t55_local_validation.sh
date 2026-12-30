#!/usr/bin/env bash
# LOCAL ONLY. No provider, working database, public data, or real key access.
# Reads schema-only + Alembic marker from an explicitly approved local test_schema.
# Creates a throwaway PostgreSQL 16 Docker container on this computer only.
set -euo pipefail
umask 077
cd "$(git rev-parse --show-toplevel)"
expected_sha=${1:?Usage: SOURCE_PGSERVICE=... SOURCE_SCHEMA_QUIESCENT=1 SOURCE_LOCAL_CONFIRMED=1 LOCAL_DOCKER_CONFIRMED=1 bash scripts/ops/p11_t55_local_validation.sh EXPECTED_SHA}
[[ $expected_sha =~ ^[0-9a-f]{40}$ ]] || { echo 'Expected a full commit SHA' >&2; exit 2; }
[[ $(git rev-parse HEAD) == "$expected_sha" ]] || { echo 'Wrong checkout SHA' >&2; exit 2; }
[[ -z $(git status --porcelain) && ! -e .env && ! -L .env ]] || { echo 'Use a clean detached worktree without .env' >&2; exit 2; }
: "${SOURCE_PGSERVICE:?Set a local read-only PostgreSQL service for the synthetic social_manager/test_schema (not a working/public connection)}"
[[ $SOURCE_PGSERVICE =~ ^[A-Za-z0-9_.-]+$ ]] || { echo 'Invalid source service name' >&2; exit 2; }
[[ ${SOURCE_LOCAL_CONFIRMED:-} == 1 ]] || { echo 'Confirm source port 5432 belongs to a PostgreSQL instance on this computer, not a tunnel/forward to another host' >&2; exit 2; }
[[ ${SOURCE_SCHEMA_QUIESCENT:-} == 1 ]] || { echo 'Confirm the named synthetic source schema has no concurrent writer or migration' >&2; exit 2; }
PY="$PWD/.venv/bin/python"
[[ -x $PY ]] || { echo 'Install requirements/dev.txt in the fresh worktree .venv first' >&2; exit 2; }
"$PY" -c 'import sys; assert sys.version_info[:2] == (3, 14)'
"$PY" -m pip check
for bin in docker psql pg_dump; do command -v "$bin" >/dev/null; done
[[ ${LOCAL_DOCKER_CONFIRMED:-} == 1 ]] || { echo 'Confirm Docker daemon is on this local computer' >&2; exit 2; }
[[ -z ${DOCKER_HOST:-} && -z ${DOCKER_CONTEXT:-} ]] || { echo 'Unset Docker overrides; select and verify a local Unix-socket context' >&2; exit 2; }
local_context=$(docker context show)
endpoint=$(docker context inspect "$local_context" --format '{{.Endpoints.docker.Host}}')
[[ $endpoint == unix:///* && -S ${endpoint#unix://} ]] || { echo 'Refusing remote, missing, or non-Unix-socket Docker context' >&2; exit 2; }
docker_local() { docker --context "$local_context" "$@"; }
dump_version=$(pg_dump --version | awk '{print $3}')
psql_version=$(psql --version | awk '{print $3}')
[[ $dump_version == 16.* && $dump_version == "$psql_version" ]] || { echo 'Use matching PostgreSQL 16 pg_dump and psql client releases' >&2; exit 2; }
git fetch --prune origin dev
base=$(git rev-parse origin/dev)
git merge-base --is-ancestor "$base" "$expected_sha" || { echo 'Candidate is not synchronized to fresh origin/dev; stop and ask for a refreshed SHA' >&2; exit 2; }
head=$(
  "$PY" - <<'PY'
from pathlib import Path
from scripts.ci.checks import migration_graph
_, heads = migration_graph(Path('migrations/current'))
assert heads == ['0015'], heads
print(heads[0])
PY
)
# The source is read-only, uses only explicit test_schema, and is never copied wholesale.
# libpq service credentials are supplied locally; no DSN/password is passed on argv.
# Explicit connection parameters take precedence over service-file defaults.
# In particular hostaddr must be pinned as well as host to prevent remote aliases.
source_conninfo="service=$SOURCE_PGSERVICE host=127.0.0.1 hostaddr=127.0.0.1 port=5432 dbname=social_manager options='-c default_transaction_read_only=on' connect_timeout=5"
source_cli() {
  local program=$1; shift
  env -u PGHOST -u PGHOSTADDR -u PGPORT -u PGDATABASE -u PGUSER -u PGPASSWORD \
    -u PGSERVICE -u PGOPTIONS "$program" --dbname="$source_conninfo" "$@"
}
source_state() {
  source_cli psql -X -At -v ON_ERROR_STOP=1 -c \
    "SELECT current_database(), current_setting('server_version_num')::int/10000, current_setting('server_encoding'), current_setting('transaction_read_only'), COALESCE(inet_server_port()=5432, false), (SELECT string_agg(version_num, ',' ORDER BY version_num) FROM test_schema.alembic_version), current_setting('is_superuser');"
}
expected_source="social_manager|16|UTF8|on|t|$head|off"
[[ $(source_state) == "$expected_source" ]] || { echo 'Source must be local PostgreSQL 16 UTF8 social_manager/test_schema, aligned to candidate head, read-only session and non-superuser. No writes attempted.' >&2; exit 2; }
report=$(mktemp -d "${TMPDIR:-/tmp}/p11-t55-evidence.XXXXXXXX")
scratch=$(mktemp -d "${TMPDIR:-/tmp}/p11-t55-private.XXXXXXXX")
container=''
container_name=''
checks_passed=0
cleanup() {
  rc=$?
  trap - EXIT
  if [[ -n $container_name ]]; then
    # Successful daemon listing distinguishes a removed container from a dead daemon.
    if ! owned=$(docker_local ps -a --no-trunc --filter "label=p11-t55-isolated=$suffix" --format '{{.ID}} {{.Names}}'); then
      echo 'ERROR: cannot verify disposable container cleanup (Docker unavailable)' >&2; rc=1
    else
      if [[ -n $owned ]]; then
        if [[ ! $owned =~ ^([0-9a-f]{64})[[:space:]]${container_name}$ || ( -n $container && $owned != "$container $container_name" ) ]]; then
          echo 'ERROR: unexpected container identity; no cleanup attempted' >&2; rc=1
        else
          docker_local rm -f "${owned%% *}" >/dev/null || rc=1
        fi
      fi
      if ! remaining=$(docker_local ps -a --no-trunc --filter "label=p11-t55-isolated=$suffix" --format '{{.ID}} {{.Names}}') || [[ -n $remaining ]]; then
        echo 'ERROR: disposable container removal not verified' >&2; rc=1
      else
        echo 'Disposable container absent; temporary data volume discarded' >> "$report/cleanup.txt"
      fi
    fi
  fi
  rm -rf -- "$scratch" || rc=1
  if [[ $checks_passed == 1 && $rc == 0 ]]; then
    printf 'PASS: exact 24 tests, layout/row fingerprints unchanged, container removal verified\n' | tee "$report/result.txt"
  fi
  unset POSTGRES_PASSWORD T55_RUNNER_PASSWORD runner_password credential_key pii_key pii_index rate_key secret_key target_url
  printf 'Evidence: %s\n' "$report"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
printf 'candidate=%s\ndev=%s\nrevision=%s\nsource=%s\n' "$expected_sha" "$base" "$head" "$expected_source" > "$report/identity.txt"
printf 'docker_context=%s\npg_client_version=%s\nsource_loopback_local_attested=1\n' "$local_context" "$dump_version" >> "$report/identity.txt"
source_cli pg_dump --schema-only --schema=test_schema --no-owner --no-privileges --quote-all-identifiers --lock-wait-timeout=5000 > "$scratch/source-ddl.sql"
source_cli pg_dump --data-only --table=test_schema.alembic_version --no-owner --no-privileges --quote-all-identifiers --lock-wait-timeout=5000 > "$scratch/source-marker.sql"
[[ $(source_state) == "$expected_source" ]] || { echo 'Source revision or identity changed during dump' >&2; exit 2; }
suffix=$("$PY" -c 'import secrets; print(secrets.token_hex(6))')
schema="test_p21t11_$suffix"
# Only rewrite the exact reviewed synthetic schema identifier in DDL/marker.
# Do not rewrite public references, and refuse any such dependency.
"$PY" - "$scratch" "$schema" <<'PY'
from pathlib import Path
import re, sys
root, schema = Path(sys.argv[1]), sys.argv[2]
assert re.fullmatch(r'test_p21t11_[0-9a-f]{12}', schema)
for kind in ('ddl', 'marker'):
    text = (root / f'source-{kind}.sql').read_text()
    if re.search(r'(?<![\w])(?:"public"|public)\s*\.', text) or re.search(r'(?im)^.*search_path.*\bpublic\b', text):
        raise SystemExit('Source dump references public; refuse rather than rewrite it')
    rewritten = re.sub(r'(?<![\w])test_schema(?![\w])', schema, text)
    if rewritten == text or re.search(r'(?<![\w])test_schema(?![\w])', rewritten):
        raise SystemExit('Unexpected schema relocation')
    (root / f'target-{kind}.sql').write_text(rewritten)
PY
# Random synthetic credentials only, generated independently; never use .env or a real key.
random_secret() { "$PY" -c 'import secrets; print(secrets.token_urlsafe(32))'; }
fernet_key() { "$PY" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'; }
POSTGRES_PASSWORD=$(random_secret); export POSTGRES_PASSWORD
T55_RUNNER_PASSWORD=$(random_secret); export T55_RUNNER_PASSWORD
runner_password=$T55_RUNNER_PASSWORD
credential_key=$(fernet_key); pii_key=$(fernet_key); pii_index=$(fernet_key); rate_key=$(fernet_key); secret_key=$(random_secret)
container_name="p11-t55-$suffix"
container=$(docker_local run -d --rm --name "$container_name" --label "p11-t55-isolated=$suffix" \
  --publish '127.0.0.1::5432' --tmpfs '/var/lib/postgresql/data:rw,size=1024m' \
  -e POSTGRES_PASSWORD -e POSTGRES_DB=t55_checks -e POSTGRES_INITDB_ARGS='--encoding=UTF8' postgres:16)
[[ $container =~ ^[0-9a-f]{64}$ ]] || { echo 'Unexpected container ID' >&2; exit 2; }
for attempt in $(seq 1 60); do
  if docker_local exec "$container" pg_isready -h 127.0.0.1 -U postgres -d t55_checks >/dev/null 2>&1; then break; fi
  sleep 1
done
docker_local exec "$container" pg_isready -h 127.0.0.1 -U postgres -d t55_checks >/dev/null
mapping=$(docker_local port "$container" 5432/tcp)
[[ $mapping =~ ^127\.0\.0\.1:([0-9]{1,5})$ ]] || { echo 'Non-loopback or unexpected port mapping' >&2; exit 2; }
port=${BASH_REMATCH[1]}
[[ $port != 5432 ]] || { echo 'Refusing production-like port' >&2; exit 2; }
# Superuser commands run exclusively inside the newly created container, not via the source service.
# Test role is not database owner or superuser, and has neither USAGE nor CREATE on public.
docker_local exec -i -e T55_RUNNER_PASSWORD "$container" psql -X -U postgres -d t55_checks -v ON_ERROR_STOP=1 <<'SQL'
\getenv runner_password T55_RUNNER_PASSWORD
CREATE ROLE t55_runner LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD :'runner_password';
REVOKE ALL ON DATABASE t55_checks FROM PUBLIC;
GRANT CONNECT, CREATE, TEMPORARY ON DATABASE t55_checks TO t55_runner;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM t55_runner;
SQL
unset POSTGRES_PASSWORD T55_RUNNER_PASSWORD
# Explicit target endpoint for every host command. Never inherit PG environment or source service.
target_cli() {
  env -i PATH="$PATH" HOME="$scratch" LANG=C PGHOST=127.0.0.1 PGPORT="$port" PGDATABASE=t55_checks \
    PGUSER=t55_runner PGPASSWORD="$runner_password" PGCONNECT_TIMEOUT=5 "$@"
}
target_psql() { target_cli psql -X -v ON_ERROR_STOP=1 "$@"; }
[[ $(target_psql -At -c "SELECT current_database(),current_user,current_setting('is_superuser'),has_schema_privilege(current_user,'public','USAGE'),has_schema_privilege(current_user,'public','CREATE'),current_setting('server_version_num')::int/10000,current_setting('server_encoding');") == 't55_checks|t55_runner|off|f|f|16|UTF8' ]] || { echo 'Target isolation check failed' >&2; exit 2; }
target_psql --single-transaction -f "$scratch/target-ddl.sql" > "$report/restore-ddl.log"
target_psql --single-transaction -f "$scratch/target-marker.sql" > "$report/restore-marker.log"
[[ $(target_psql -At -c "SELECT string_agg(version_num, ',' ORDER BY version_num) FROM \"$schema\".alembic_version;") == "$head" ]] || { echo 'Actual copied Alembic marker differs from candidate' >&2; exit 2; }
# Compare exact schema-only DDL after normalizing only schema name and pg_dump's version/restrict wrappers.
target_cli pg_dump --schema-only --schema="$schema" --no-owner --no-privileges --quote-all-identifiers > "$scratch/restored-ddl.sql"
"$PY" - "$scratch" "$schema" <<'PY'
from pathlib import Path
import re, sys
root, schema = Path(sys.argv[1]), sys.argv[2]
def normalized(path, name):
    text = re.sub(r'(?<![\w])' + re.escape(name) + r'(?![\w])', 'schema_placeholder', path.read_text())
    return [line for line in text.splitlines() if not re.match(r'^(?:\\(?:un)?restrict\s|-- Dumped from database version |-- Dumped by pg_dump version )', line)]
a, b = normalized(root/'source-ddl.sql', 'test_schema'), normalized(root/'restored-ddl.sql', schema)
if a != b:
    # DDL only; stop instead of accepting an unexplained difference.
    # Local runner can repeat the schema-only dumps and inspect their diff.
    raise SystemExit('Restored DDL differs after allowed normalization; no tests run')
print('Restored DDL matches source exactly after allowed normalization')
PY
printf 'target_schema=%s\ncontainer_image=%s\n' "$schema" "$(docker_local inspect --format '{{.Image}}' "$container")" >> "$report/identity.txt"
target_psql -At -c 'SELECT version();' >> "$report/identity.txt"
mkdir -p "$scratch/home" "$scratch/attachments" "$scratch/chat" "$scratch/runtime" "$scratch/tmp"
target_url="postgresql://t55_runner:${runner_password}@127.0.0.1:${port}/t55_checks"
# All application commands get a clean environment. The dummy working schema has no tables;
# conftest redirects to the approved named schema before importing app.
app_run() {
  local app_schema=$1; shift
  env -i PATH="$PATH" HOME="$scratch/home" TMPDIR="$scratch/tmp" LANG=C.UTF-8 PYTHON_DOTENV_DISABLED=1 \
    ENVIRONMENT=test DEBUG=false LOG_LEVEL=WARNING SCHEDULER_ENABLED=false USER_SERVICE_PLANS_ENABLED=false DB_POOL=null \
    POSTGRES_URL="$target_url" TEST_POSTGRES_URL="$target_url" DB_SCHEMA="$app_schema" DB_TEST_SCHEMA="$schema" \
    SECRET_KEY="$secret_key" CREDENTIALS_KEY="$credential_key" PII_ENCRYPTION_KEYS="$pii_key" PII_INDEX_KEY="$pii_index" RATE_LIMIT_KEY="$rate_key" \
    ATTACHMENT_STORAGE_DIR="$scratch/attachments" CHAT_ATTACHMENT_STORAGE_DIR="$scratch/chat" RUNTIME_STATE_DIR="$scratch/runtime" \
    "$PY" "$@"
}
# Copy only the actual marker, never stamp. Seed canonical synthetic references without create_all,
# reset, legacy guard reinstall, or production bootstrap; validate exact migrated schema first.
app_run "$schema" - <<'PY' > "$report/seed.log"
import asyncio
from sqlalchemy import text
from app.core.config import settings
from app.core.database import async_engine
from app.models import Base
from scripts.setup_test_db import check_existing_schema, _seed_reference_rows
async def main():
    assert settings.DB_SCHEMA.startswith('test_p21t11_')
    async with async_engine.connect() as conn:
        await conn.execute(text('set transaction isolation level repeatable read, read only'))
        await check_existing_schema(conn, Base.metadata, settings.DB_SCHEMA, require_all_tables=True)
    await _seed_reference_rows()
    await async_engine.dispose()
asyncio.run(main())
PY
# No baseline ciphertexts, note attachments or retained file rows; the test creates its own synthetic data.
for table in user_credentials workspace_connection_secrets personal_connector_authorizations telegram_login_attempts telegram_login_request_keys llm_providers llm_catalogs onec_query_history task_note_attachments file_insight_mounts file_insight_attempts file_private_insights file_insight_object_states; do
  [[ $(target_psql -At -c "SELECT count(*) FROM \"$schema\".\"$table\";") == 0 ]] || { echo "Unexpected pre-existing rows in $table" >&2; exit 2; }
done
app_run t55_forbidden_working -m alembic heads | tee "$report/alembic-heads.txt"
app_run "$schema" -m scripts.ci.schema_inventory "$schema" "$report/before-layout.json"
row_inventory() {
  app_run "$schema" - "$1" <<'PY'
import hashlib, json, os, sys
import psycopg
from psycopg import sql
schema = os.environ['DB_SCHEMA']
with psycopg.connect(os.environ['TEST_POSTGRES_URL']) as conn, conn.cursor() as cur:
    cur.execute('SELECT nspname FROM pg_namespace WHERE nspname NOT LIKE %s AND nspname <> %s ORDER BY 1', ('pg_%','information_schema'))
    namespaces = [r[0] for r in cur]
    cur.execute('SELECT tablename FROM pg_tables WHERE schemaname=%s ORDER BY 1', (schema,))
    tables = [r[0] for r in cur]
    rows = {}
    for table in tables:
        cur.execute(sql.SQL('SELECT to_jsonb(t)::text FROM {}.{} AS t ORDER BY 1').format(sql.Identifier(schema),sql.Identifier(table)))
        h, count = hashlib.sha256(), 0
        for (row,) in cur:
            data = row.encode(); h.update(len(data).to_bytes(8,'big')); h.update(data); count += 1
        rows[table] = {'count':count,'sha256':h.hexdigest()}
    cur.execute('SELECT sequencename FROM pg_sequences WHERE schemaname=%s ORDER BY 1',(schema,))
    sequences = {}
    for name in [r[0] for r in cur]:
        cur.execute(sql.SQL('SELECT last_value,is_called FROM {}.{}').format(sql.Identifier(schema),sql.Identifier(name)))
        sequences[name] = cur.fetchone()
with open(sys.argv[1],'w') as f: json.dump({'namespaces':namespaces,'rows':rows,'sequence_values':sequences},f,indent=2,sort_keys=True)
PY
}
row_inventory "$report/before-rows.json"
tests=(tests/security/test_p21_t11_postgres.py tests/security/test_p12_t14_key_rotation.py tests/integrations/test_p12_t12_private_storage_pg.py::test_credential_rotation_requires_explicit_private_result_purge_and_rolls_back)
# Keep real root conftest -- never --noconftest, never parallel.
app_run t55_forbidden_working -m pytest --collect-only -p no:cacheprovider -o addopts='' -q --tb=short --no-header "${tests[@]}" | tee "$report/collection.txt"
grep -Eq '^24 tests collected' "$report/collection.txt" || { echo 'Test selection changed; stop' >&2; exit 2; }
set +e
app_run t55_forbidden_working -m pytest -p no:cacheprovider -o addopts='' -q --tb=short --no-header --junitxml="$report/pytest.xml" "${tests[@]}" > "$report/pytest.log" 2>&1
pytest_rc=$?
app_run "$schema" -m scripts.ci.schema_inventory "$schema" "$report/after-layout.json"
after_layout_rc=$?
app_run "$schema" -m scripts.ci.schema_inventory "$schema" --diff "$report/before-layout.json" > "$report/layout-diff.txt"
layout_rc=$?
row_inventory "$report/after-rows.json"
rows_rc=$?
set -e
"$PY" - "$report" <<'PY'
from pathlib import Path
import json,sys,xml.etree.ElementTree as ET
p=Path(sys.argv[1]); a=json.loads((p/'before-rows.json').read_text()); b=json.loads((p/'after-rows.json').read_text())
changed=[k for k in sorted(a['rows'].keys() | b['rows'].keys()) if a['rows'].get(k)!=b['rows'].get(k)]
assert a['namespaces']==b['namespaces'] and not changed, f'Leftover namespaces or changed table digests: {changed}'
assert not any(n.startswith('test_p21t11_') and n not in a['namespaces'] for n in b['namespaces'])
print('All baseline row counts and SHA-256 digests and namespaces unchanged. Synthetic sequence counters may advance; entire container is discarded.')
x=ET.parse(p/'pytest.xml').getroot(); suites=[x] if x.tag=='testsuite' else list(x.findall('testsuite'))
counts={k:sum(int(s.get(k,'0')) for s in suites) for k in ('tests','failures','errors','skipped')}
print(counts); assert counts=={'tests':24,'failures':0,'errors':0,'skipped':0}, counts
PY
[[ $pytest_rc == 0 && $after_layout_rc == 0 && $layout_rc == 0 && $rows_rc == 0 ]] || { echo 'Validation failed; review local evidence. No acceptance.' >&2; exit 1; }
checks_passed=1
