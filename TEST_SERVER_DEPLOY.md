# Test server deploy: clean install or existing database

Temporary handoff for the test server. Remove this file when both routes are
covered by the regular [deployment guide](docs/platform/DEPLOYMENT.md).

## Choose a route

| Starting point | What to do |
| --- | --- |
| You only need to test the new application | Start a separate **clean** test instance; leave the old stack and volume in place. |
| You must keep the existing installation's data | Run the **read-only** check first. Rehearse the identified route on a restored copy before switching anything. |

## Clean test instance

Use a new Compose project, PostgreSQL 16 UTF-8 volume and test-only configuration.
Do not reuse the old project's volume, credentials or automation. Keep the test
instance private and the background runtime, scheduler and providers disabled.

The explicit [Initial profile](docs/platform/INITIAL_BASELINE.md) has been tested
in an isolated Docker build, including first owner setup, login through HTTPS and
restart. The ordinary VPS installer still selects the historical migration path.

**New test-only installer.** The container path passed isolated Docker
verification, including loopback readiness, HTTPS login and restart. The full
installer still needs a first run on the operator's own local Docker engine. Run from the exact reviewed checkout
with Python 3.10+, local Docker Engine 28+, Compose 2.20+, Buildx and a TTY.
Start with the same command and `--dry-run` to see the plan without creating
anything:

```bash
python3 scripts/ops/install_test_vps.py --public-url https://test.example.com --dry-run
```

Replace the HTTPS URL. Add `--rootless` when using your own rootless Docker.
Once the entry point has been verified on its intended host, omit `--dry-run`
for the isolated install. The default bind is `127.0.0.1:18080`; use `--port`
to choose a different unused loopback port. Only a dedicated Nginx relay is
published. API, PostgreSQL and Redis have no host ports. The URL is configuration,
not a DNS, TLS or proxy setup command. Verify restricted HTTPS and login separately.

To resume an interruption after the database target was recorded, repeat the
same command with `--resume`, using the same checkout, Docker mode, URL, port
and state directory. If a local trusted build CA is required, supply it once
with `--build-ca /path/to/approved-ca.pem` and omit it on resume. Preserve the
private state directory printed by the installer; do not copy it to another
host or use it as a backup. A target mismatch or incomplete proof stops rather
than reusing/resetting an existing database. Do not substitute the ordinary
staging or production deploy command.

## Existing database: inspect, do not update

From the old checkout, `git rev-parse HEAD` gives the source commit if it is the
one actually deployed. If the app runs from an image, record the immutable
digest of the running image instead.

Run the diagnostic with Python 3 and `psql`. Use one explicit connection stanza
already configured in your protected `~/.pg_service.conf` (or pass
`--service-file`). It must name the correct host/socket, port, database and user.
A TCP connection requires `sslmode=verify-full`. Use your usual protected
passfile/local authentication, not a password in the service or command.

```bash
python3 scripts/ops/preflight_db_upgrade.py \
  --service partner-test --database example --schema public
```

Replace the example service, database, and schema. An optional `--build-ref`
records the exact deployed commit or `sha256:` image digest; it is never inferred.
Share the JSON only. Exit 0 describes a candidate route, not approval to apply;
2 is HOLD or invalid usage; 1 means the diagnostic could not complete. A HOLD is
not permission to reset or override anything.

If the service is not yet configured, use the old installation's existing
PostgreSQL session. Replace `public` only with the confirmed schema:

```sql
BEGIN READ ONLY;
SHOW server_version;
SELECT version_num FROM public.alembic_version ORDER BY version_num;
ROLLBACK;
```

Report only the code SHA or image digest, PostgreSQL version, schema and
Alembic revision. If the version table is missing or contains multiple rows,
report that instead. Do not send passwords, connection strings, keys, backups
or data. Do not run Initial, reset, stamp or update to `head` on the old volume
as a diagnostic.

An old Legacy database may need an explicitly reviewed T101 transition before
ordinary migrations continue. An already-contracted database can stay on the
historical graph. A successful clean install says nothing about migration
eligibility for an existing database.

## Before any switch

Verify a restorable backup on a separate target. Rehearse the chosen route
without providers or background delivery. Check owner login, roles, retained
records and reading of encrypted fields with the original keys kept locally.
Keep the old instance untouched until the replacement passes those checks.
