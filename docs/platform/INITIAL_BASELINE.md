# P7-T10 opt-in initial PostgreSQL graph

The normal `alembic upgrade head` path remains the historical graph. The
separate `initial` profile starts a *new empty* PostgreSQL 16 UTF8 database
at `baseline_0191`. It is not a migration or recovery path for an existing
installation. Do not run these commands against an existing development,
staging, production, or shared test database.

For a disposable, freshly created database, stop application processes and
other database clients. Configure `POSTGRES_URL` for that named database,
`DB_SCHEMA=public`, and the normal application configuration for synthetic
owner setup. Confirm the target before running, from the repository root:

```bash
.venv/bin/alembic --name initial upgrade head
.venv/bin/alembic --name initial current
.venv/bin/python -m scripts.setup.first_install
```

`current` must report `baseline_0191`. The initial revision installs a pinned
schema-only artifact, two fixed social platforms and thirteen fixed scenario
presets. Regular first-install setup still seeds the access catalogs and
prompts for the first owner. It does not start the scheduler or any provider.
Verify the API readiness separately with runtime disabled. Repeating the
initial-profile upgrade at its head is an Alembic no-op, not a repair or reset
for disabled, edited, or deleted catalog entries.

Keep using the explicitly selected `initial` profile for Alembic on this
disposable database; switching between graphs will not adopt a schema.
No marker-stamping or downgrade procedure is provided. The clean installer
refuses a nonempty or unsupported target. The surrounding offline deployment
procedure is still required; the preflight checks are not an exclusion lock
against other processes connecting later.


## Access bootstrap contract

The `baseline_0191` revision is excluded from the shared post-migration model
registrar. Immediately after the initial-profile upgrade, only the marker,
two platform rows and thirteen scenario-template rows are populated. Access
catalogs, role grants and the first owner belong to `scripts.setup.first_install`.
A repeat initial-profile upgrade after bootstrap must preserve those records
and sequence values. An opt-in PostgreSQL test in
`tests/tooling/test_p7_t10_initial_postgres.py` checks this boundary against a
separately provisioned exclusive private fixture; it never resets a database.

## Separate unresolved deployment questions

- Production second hop: selecting the graph and the subsequent migration path
  for an already-installed deployment needs its own reviewed transition.
- Staging route: the executable image/deployment entrypoint has not been changed
  or verified by this opt-in graph patch.
- Resume after schema or after bootstrap: deployment-level interrupted-run
  recovery still needs a separate end-to-end rehearsal. An Alembic head no-op
  alone does not establish the surrounding deployment resume contract.
