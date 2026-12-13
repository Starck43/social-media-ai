# Test conventions

Use the assigned task's test-runner skill and read only its card plus the
relevant [test](../docs/process/COLLABORATION.md#tests) or
[database](../docs/process/COLLABORATION.md#database) procedure.

- A DB run is a prepared recipe, not research: the card supplies the schema,
  ordered commands, reset/cleanup and inventory paths. A tester that has to
  discover `initdb`, `setup_test_db.py` or fixtures stops at ~1M input tokens or
  ~20 turns and reports the missing recipe instead of exploring. A killed
  research child yields no evidence.

- Group tests by domain under `tests/<domain>/` (for example `billing/`,
  `security/`, `jobs/`, `web/`, `collection/`). Keep root for pytest bootstrap,
  `conftest.py` and package metadata.
- Name new task tests `test_<task-id>_<topic>.py`, e.g.
  `tests/billing/test_p2_t15_cap_replay.py`. Put reusable fixtures, presets,
  factories and doubles in `tests/shared/`; use descriptive shared names without
  a consumer task ID. Group other assets by purpose and include the task ID.
- Move existing files only when assigned and after updating every importer and
  path-sensitive loader. Avoid unrelated tree reshuffles. Do not bare-import a
  suite across domains; use stable shared helpers.
- Classify DB use by fixtures/imports/resources, not test filename. DB tests use
  root conftest, validated `test_schema` and serialized exclusive ownership.
  Never create test records in public schema without explicit Superuser approval.
  Remove and verify all per-run synthetic test-schema records after tests,
  including committed fixtures; registered persistent mock/reference fixtures
  with stable documented ids may stay seeded in the shared schema (they are
  baseline in the inventory, not leftovers). Snapshot the target schema layout
  before and after a DB run with `scripts/ci/schema_inventory.py <schema> <file>`
  and compare with `--diff`; a spot check of "existing objects still present"
  does not prove the run added nothing. Do not bypass `conftest` or parallelize
  without proving isolation. The shared `test_schema` is the default target and
  is kept upgraded to the dev Alembic head: lag behind dev is routine drift —
  upgrade it under exclusive ownership and record before/after revisions, do not
  spawn a per-task schema for lag (that spends tokens and leaves the shared
  schema stale). An isolated schema is only a named card exception (destructive
  downgrade cycle, or parallel runs that cannot serialize): record its reason,
  baseline and head, and drop it after the run. If the shared revision is not an
  ancestor of the dev head or the upgrade fails, that is a schema-access/baseline
  problem — report it instead of debugging the fixtures or resetting around it.
  A suite whose own
  autouse guard forbids any `app` import cannot run
  under the root conftest; it is skipped there with that reason and runs as
  `PYTHONPATH=.:tests pytest <file> --noconftest -p no:cacheprovider -o addopts=""`
  (today only `tests/api/test_http_user_response_privacy.py`, see its audit).
- Strengthen observable contracts; preserve authorization and tenant checks.
  Mock only external, paid or irreversible boundaries, never the module under
  test; each mock asserts the interaction it replaces and returns
  production-shaped data. Never weaken an assertion, edit an expectation or
  reshape a fixture to obtain PASS — that is a finding, not a fix. A regression
  test is evidence only after a red-green check: it fails on the pre-change
  revision and passes on the candidate. A run-only tester changes no source and
  authors no tests. No full suite without owner request. Do not commit logs,
  caches or generated test data.

Report exact test paths, command, tested revision, exit/counts, failures and
cause, unrun checks, DB cleanup, and documentation actually read in the task
card or PR body. Unknown counts remain unknown.
