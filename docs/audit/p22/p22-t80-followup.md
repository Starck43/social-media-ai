# P22-T80 follow-up audit — task workspace

Verdict **ACCEPTED** 2026-12-14 for `a6e4647171aaa8ed7dabde03732d4ff10bb823a7`
([PR #600](https://github.com/Starck43/social-media-ai/pull/600), Draft, base `dev 68e6e5a1`).
Independent reviewer: `free-pi/deepseek-v4.1-flash#medium` (fresh worktree
`/private/tmp/audit-p22-t80`), route resolved without Perch/native fallback.
Executor: Astra High / Sol. PR not merged at audit time.

## Scope

15 paths, +942/−301: card results link and measured run-phase progress
(`_task_item_card.html`, `task_card_progress.py`, `_active_runs`), compact revision
history with deterministic comparison and browser-local hiding
(`task_execution_plans.py`, `task_surface.py`, sidebar template/JS), docked collection
settings, shared model picker in `task` mode, wider desktop workspace with modal
panel on small screens, CSS/JS/tests and the task card. No migration, dependency,
provider call or DB-schema change.

## Checks (exact revision)

- `pytest -q tests/unit_web/test_p22_t80_task_card_progress.py tests/unit_web/test_p22_t80_revision_comparison.py` → **31 passed**
- `pytest -q tests/unit_web/test_p22_t80_task_instructions.py` (Chromium) → **2 passed** (3 viewport cases + standalone paged sources)
- `pytest -q tests/unit_web/test_p22_t08_task_hub.py tests/unit_web/test_task_detail_progress.py` → **40 passed**
- `pytest -q tests/unit_web/test_p22_t70_task_methodology_sidebar.py` → **2 passed**
- Reviewer regression on the join change: `tests/planner/test_p22_t53_run_status_db.py` → **4 passed**
- Isolated PostgreSQL lane; no schema diff expected or produced.

## Criteria

1. Results action next to the card action; percentage only for `status=running` with a
   consistent measured phase — met (`task_card_progress.py`, `_run_progress.html`,
   `_task_item_card.html`). Unknown/stale/dry-run/invalid counts yield no bar.
2. Wider desktop workspace, one scroll owner, native modal on narrow screens, single
   instructions entry, docked collection settings retaining `#task-edit` membership,
   validation and dirty baseline, compact paged sources, shared chat model picker,
   larger instruction field, in-place scenario modal — met; browser test covers
   desktop/mobile/read-only, resize, reload, FormData and focus return.
3. Compact history, escaped adjacent comparison limited to `base_prompt`, gated on
   task visibility and `agentscenario VIEW`; reversible hiding in `localStorage`
   (`workspace:user:task`) with no server mutation; rollback still creates a new
   revision — met.
4. Scope/gates/tenant isolation preserved; no destructive or new agent writes.

## Non-blocking notes

- ~~`task_hub.py` still uses `distinct(<expression>)` — move to
  `postgresql.distinct_on`.~~ Closed by PR #607.
- ~~`counted_phase_progress` requires `percent == int(processed*100/total)`; a future
  producer that rounds will silently lose the card bar.~~ Closed by PR #607.
- Authenticated seeded localhost smoke (real task list/drawer, chat launcher clearance,
  shared-scenario permissions/save, settings POST, authorized adjacent revisions)
  remains unrun and is handed off in `docs/tasks/p22-t80.md`.
- The ROADMAP row still names `feat/p22-t80-agent-instructions` while this increment
  lives on `feat/p22-t80-task-workspace` (recorded in the card only). The executor
  should correct the branch column when the row is next touched.

## Follow-up fix audit — `d757caab` (PR #607)

Verdict **ACCEPTED** 2026-12-14 for `d757caab177ebc0b6a776551e2fc399272c03797`
([PR #607](https://github.com/Starck43/social-media-ai/pull/607), Draft, base
`dev 6f6e0c4e`). Independent reviewer: `free-pi/deepseek-v4.1-flash#medium`.
3 paths, +20/−5; no migration, dependency, provider or schema change.

- **SQL unchanged, warning gone**: `.distinct(TaskRun.task_id)` →
  `.ext(distinct_on(TaskRun.task_id))` in `_latest_runs` and `_active_runs` compiles to
  byte-identical SQL on SQLAlchemy 2.1.4 (`DISTINCT ON (task_id)`, `ORDER BY task_id,
  id DESC`, tenant+job+task_run join and `pending|running` filter intact); the legacy
  form raised `SADeprecationWarning`, the candidate does not.
- **Rounding tolerated**: `percent = processed*100//total` from validated ints; the
  producer's value is only an "is measured" marker plus a `0..100` range check. Guards
  kept: `status=running`, running measurable phase, `type(...) is int`, `0 <= processed
  <= total <= 1e9`, `total != 0`. Dry-run/unmeasured (`None`), stale/unknown and
  pending still yield no bar; no aggregation or task-state inference.
- **Red-green**: `tests/unit_web/test_p22_t80_task_card_progress.py` — 30 passed on the
  candidate, 3 failed / 27 passed with the same file on base `6f6e0c4e`.
- black/isort/flake8 (120) and `git diff --check` clean.
- Not verified here (as recorded in the PR): real PostgreSQL rows and the authenticated
  seeded smoke — same handoff as the increment above.

## Next action

Merge `a6e46471` into `dev` (accepted revision only) once the PR is marked ready;
delete `feat/p22-t80-task-workspace` after merge. The task stays `IN_PROGRESS`
until integration and the seeded smoke are settled.
