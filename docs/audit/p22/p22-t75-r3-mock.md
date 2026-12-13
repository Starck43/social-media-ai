# P22-T75 R3-mock — fixture-only CRM task transitions

2026-12-13 · [PR #598](https://github.com/Starck43/social-media-ai/pull/598) merged `a7c71139` · [evidence comment](https://github.com/Starck43/social-media-ai/pull/598#issuecomment-7678641941) · [card](../../archive/tasks/p22-t75.md) · task row removed; R3-live is the owner's gate

**Verdict: ACCEPTED** at `ac2cc2908194910b517d51cd4419a9da1d662670` (base `19435085`, 7 paths, +699/−1). Local audit, native project environment; reviewer model `opencode/deepseek-v4.1-flash-free`, no child route.

## Evidence

- `python -m pytest --collect-only -q tests/integrations/test_p22_t75_crm_transition_db.py` → 7 collected. The report's "native collection impossible" holds only for its partial container.
- DB-exempt focused suite (`test_p22_t11_external_tasks.py`, `test_p22_t75_crm_transition_unit.py`, `test_p22_t75_crm_read.py`) → **46 passed**; the report's four deselections pass natively.
- Isolated schema `test_p22_t75_r3_audit_<ts>`: `python -m scripts.setup_test_db` → `schema_inventory.py` before → `test_p22_t75_crm_transition_db.py` **7 passed** → `schema_inventory.py --diff` exit 0, no drift, no teardown errors, zero synthetic rows (`workspace_connections`, `business_commands`, `business_command_targets`, `action_audit_events`, `plan-%` users/tenants all 0; bootstrap seed rows remain). Schema dropped afterwards.
- Card-wide regression (T11, T13, R1/R2 unit and PG lanes, new transition unit/PG) → **131 passed**.
- `black --check -l 120`, `isort --check-only --profile black --line-length 120`, `flake8 --max-line-length=120 --extend-ignore=E203,W503` on the six Python paths → clean.
- Red-green for the modified catalog guard: the old "seven CRM reads" assertion fails on the new catalog (8 entries); the new assertion pins `bitrix24 / WRITE / PinKind.CONNECTION / handler=None` and the remaining seven stay READ.
- Invariants held: no network code or provider call in the adapter, `CRM_READ_RELEASED` and the sole `live=True` site untouched, fixture imported only by tests, no migration, no ROADMAP change, no task title/contact fields/credentials in the allowlisted ledger payload.
- Two failures in `tests/connectors/test_p22_t27_catalog_connector_settings.py` reproduce on `dev` and are pre-existing, unrelated to this revision.

## Tracked caveats (resume: owner's R3-live gate)

1. The verified write composition is a test-only twin: `tests/shared/crm_transition.py` re-implements preview/approve/execute and the write gate of `app/integrations/external_tasks/worklist.py::JiraTasks`. The fixture's `gate(ref, *, actor_id, consent)` and missing `installation` keep it out of the production composition, so R3-live is not a transport-only swap: the production Bitrix24 flow and a parity test of idempotency key, payload shape, preview snapshot and approval binding are still owed.
2. `external_task.transition.v1` is declared with `handler=None`, which `resolve_task_resource` (`app/integrations/task_resources.py:202`) refuses. A live CRM write must resolve write scope through the read capability (as the fixture lane does) or add a handler.
3. The card sentence "no alternate runtime gate" is inaccurate: `FixtureFlow` is an alternate write gate, test-only and not imported from `app/`. Fix the wording when the R3-live card is written.
