# P22-T96 — Private source lifetime expansion

**ACCEPTED · 2026-12-14 · GPT-6.1 Sol (independent, explicitly authorized for #642).** This is an increment, not closeout of T96 or T85. [Archived T96 card](../../archive/tasks/p22-t96.md).

- [PR #642](https://github.com/Starck43/social-media-ai/pull/642), accepted SHA `1b2623df707d2d661d90f1b07860a88a9e7ce5f2`, tree `faeeacd30868b2b41d8803af24df856ddf9ffc6c`.
- [Merged to dev](https://github.com/Starck43/social-media-ai/commit/5693ebb0ba2824805cc13db6ac82a7c26d9b719e) at 2026-12-14T19:49:23Z. Verified merged status, base and accepted head; Compare API verified merge ancestry and no differences in all 13 delivered paths at fresh dev. No public deployment or working database action.
- [Local PostgreSQL report](https://github.com/Starck43/social-media-ai/pull/642#issuecomment-7711528638): real isolated Unix-socket PG 15.14 chain `0175 → 0176`, empty down/up and populated refusal; 1 migration regression PASS (old negative control failed as expected), 18 focused application PASS, 8 overlapping T86 integration PASS. Six unchanged permission fingerprints and 139 unchanged table counts; cleanup verified. Executor reported 33 offline tests PASS. Reviewer inspected checks and source without rerunning the database suite. The numbered `env.py` exclusion was reviewed with the migration.
- Original finding corrected: every unresolved old ownerless source requires independently reviewed evidence; read-only preflight and locked revalidation before DDL fail closed. Private lanes remain quarantined after owner deletion without altering saved shared revisions or broadening access.
- Open: real historical classification stays owner-local and private; review owner/link mapping into canonical revisions and confirmation parity as separate increments. T97 does not start on this expansion alone. No authorization to apply against public data. Merged branch/worktree cleanup not verified.

## Delivered paths

- `app/jobs/handlers.py`
- `app/models/collection/source.py`
- `app/models/managers/agent_task_manager.py`
- `app/models/managers/source_manager.py`
- `app/services/collection/source_deletion.py`
- `docs/tasks/p22-t96.md`
- `migrations/bridges/p22t96_ownership.py`
- `migrations/env.py`
- `migrations/versions/0176_p22t96_private_lanes.py`
- `scripts/schema_guards.py`
- `tests/jobs/test_p22_t96_lane_lifetime_db.py`
- `tests/jobs/test_p22_t96_ownership_cycle_db.py`
- `tests/tooling/test_p22_t96_ownership.py`
