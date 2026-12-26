# Existing PostgreSQL installation • P7-T11

Use a trusted checkout of the release with historical Alembic head `0191`.
This prepares an already contracted T101 installation at `0190` by running
the reviewed label migration. `0191` is a no-op. The separate clean-install
profile `baseline_0191` is a different graph. Do not run Initial or stamp the
working database. Older, mixed and unsupported installations need a separate
upgrade plan.

## On the database host

Run as a non-root user from the project root on macOS or Linux. Use the project's
Python environment and configuration, including the original keys. Set
`DB_SCHEMA=public` and a direct loopback `POSTGRES_URL` with explicit username,
database and no query parameters. Check environment overrides first. Use a trusted
database administrator with full backup access including pg_control_system,
all schemas and sequences. PostgreSQL 15/16 UTF8 and matching PostgreSQL binaries
(initdb, pg_ctl, createdb, pg_dump, pg_restore) must be on PATH. Allow space for
a full archive and private cluster in /tmp. For a VPS, run inside the appropriate
maintenance environment on that server. This is not a Compose orchestrator.

```sh
. .venv/bin/activate
python -m scripts.ops.upgrade_existing
python -m scripts.ops.upgrade_existing --rehearse
```

Optional local launcher (Node with npm, no registry download). Append the same
arguments as above. Use only the trusted release checkout, including its Python
dependencies. No npm publication or credentials in command arguments are needed.

```sh
npx --offline --yes ./scripts/ops/upgrade-cli --rehearse
```

Stop writers including workers, cron and API before applying. Verify the reported
host, database, schema and skipped label count. Run the printed `--apply TARGET`
command on the same host. Each apply takes a fresh full database archive, verifies
its private socket-only restore, rehearses and compares all public table row
fingerprints and sequences, and checks schema dumps including owners and grants.
The script locks public tables and rechecks state before running the same Alembic
step in a transaction. Only the marker and reviewed search label prefixes may
change. Keep writers stopped until the post-commit check, login and access to
encrypted records have been verified. Providers and application processes are
never started by the script.

## Recovery

The archive path is printed during step 2. Protect the full database dump as
sensitive data. Store the original role definitions, encryption keys and server
configuration separately. A dump does not include cluster globals. Default
directory is `~/.social-manager/backups`; use `--backups` outside the checkout
to override it. Only use a completed archive from a successful restore rehearsal.
On interruption or connection failure check the revision again before retrying.
If the commit succeeded but verification failed, keep writers off. Validate
`shasum -a 256 -c database.sha256` from the backup directory. Restore
`pg_restore --exit-on-error -d EMPTY_RECOVERY_DB database.dump` to a separate
empty target with the original roles, verify saved data and credentials, then
switch the application connection deliberately. Never overwrite the original
or guess a downgrade for populated search sources.
