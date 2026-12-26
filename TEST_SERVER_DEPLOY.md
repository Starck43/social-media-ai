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
Until the test-server entry point is available and verified, do not substitute
the ordinary staging or production deploy command for the Initial profile.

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
