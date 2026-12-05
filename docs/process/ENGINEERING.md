# Engineering rules

Code and verification conventions for every task. Process, statuses and evidence
live in [COLLABORATION](COLLABORATION.md); entry rules in [AGENTS](../../AGENTS.md).

## Runtime and structure

- One `python -m app.runtime` owns scheduler, worker and messenger listeners;
  Celery/Redis and Streamlit stay frozen.
- Reuse ORM managers/services and existing transaction boundaries; no ad-hoc
  engines or runtime DDL.
- Fail closed: recheck tenant and actor rights at execution, not only at render.
  Preserve confirmation/dry-run, payer/usage evidence and secrets.
- Structural changes: keep move-only and behavior edits in separate commits,
  preserve compatibility until consumers migrate, and name a safe rollback.

## Tests and mocks

- Mock only external, paid or irreversible boundaries — never the module under
  test — and make each mock assert the interaction it replaces.
- Never reshape a fixture, expectation or scenario to match the implementation.

## Style

- English in code and docs; brief Russian reports. Black and isort at line 120.
- Provider adapters in `.codex/`, `.opencode/`, `.kilo/`, `.perch/` are local
  ignored configuration; never commit them.
