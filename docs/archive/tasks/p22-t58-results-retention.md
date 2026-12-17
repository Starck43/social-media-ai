# P22-T58 — Task result deletion and configurable retention

Registry: [ROADMAP](../../../ROADMAP.md). Parent: [P22](../../phases/p22-universal-tasks.md).

## Scope and acceptance

- Delete analysis results from the task results drawer; collect-only tasks allow deleting collected data.
- Provide persisted storage/retention controls in `/web/settings`, enforced by cleanup.
- Confirm destructive actions, enforce tenant and task/source permissions, preserve other tasks and shared data.
- Verify deletion, retention, authorization and rendered controls with focused checks and independent review.

## Ownership

Branch: `feat/p22-t58-results-retention`. Worktree: `/private/tmp/social-P22-T58`.
Base: `4fd1ef57a4bdb55643ecf7087339629b77bc2b81`.
Owned scope: task results service/routes/templates, settings routes/templates, scoped retention service and required model/migration/tests. Exact paths recorded before edits.
No deployment or public database changes authorized. P6-T01 rollout remains gated.

## Decisions and evidence

- Read: README.md, AGENTS.md, docs/product/DESIGN.md; COLLABORATION sections Tasks, Delegation, Tests; task skill; P6-T01 card (existing deployment gate).
- Choice: reuse existing retention mechanisms where possible, maintain shared-source isolation; details pending source inspection. Rollback: revert task commits before deployment.
- Checks: not yet run. Implementation and independent acceptance pending.

## Implementation checkpoint

- Owner chose independent analysis/raw windows, inheriting current server defaults when empty (2026-12-10).
- Owned files: `app/services/workspace/task_result_deletion.py`, `app/services/workspace/task_results_view.py`, `app/services/result_retention.py`, `app/web/task_surface.py`, `app/web/settings.py`, `app/web/templates/web/_task_results_content.html`, `app/web/templates/web/settings.html`, `app/static/js/task-results-modal.js`, `app/models/tenancy/tenant.py`, `app/jobs/dispatcher.py`, `app/jobs/job_handlers/prune.py`, `migrations/versions/p22t58_result_retention.py`, `tests/planner/test_p22_t58_result_deletion_db.py`.
- Manual deletion detaches task artifact references, deletes unshared content, preserves shared task references, bot-action/digest evidence and execution/accounting receipts. Collect-only deletion cannot erase analysis inputs from a scenario task.
- Nullable workspace overrides use migration placeholder `p22t58_result_retention` after live dev head `0167`; NULL leaves gated legacy policy unchanged. Worker maintenance applies only explicit overrides. Ordinary prune honors overrides independently of communication retention.
- Additional documents read: ENGINEERING; tests/AGENTS; COLLABORATION Database and Migration numbering; Perch and test-runner skills. Bounded read-only native explorer inventory completed; Perch preflight unavailable (not signed in); free-pi executable absent.
- Syntax checks: compileall for changed Python modules and `node --check app/static/js/task-results-modal.js` pass after correcting an import indentation error. `git diff --check` passes. These are not functional acceptance evidence.
- DB preflight: localhost:5432/social_manager, working schema public. Owned `p22_t58_results` absent. Shared test_schema revision `p22t06_legacy_identity` differs from dev head `0167`; leave it untouched and use an isolated schema.
- Remaining: focused real-PostgreSQL deletion/retention tests, migration cycle, settings/CSRF/permission and browser controls checks, independent audit, evidence/cleanup. Do not mark READY yet.

## First verification and corrections

- Exact source `2989c668`: OpenCode build → native V2 tester (`tokenrouter/deepseek/deepseek-v4.1-flash-1017-free`), command `DB_TEST_SCHEMA=p22_t58_results scripts/ci/focused_tests.sh tests/planner/test_p22_t58_result_deletion_db.py tests/planner/test_p22_t54_task_results_db.py tests/unit_web/test_p22_t54_task_results_modal.py tests/unit_web/test_p22_t43_settings_cleanup.py`: exit 1, 18 passed / 3 failed / 0 skipped. New PostgreSQL deletion/retention scenarios passed; existing source-only fixtures lacked status and settings fields. Corrected fail-closed missing-status handling and optional template context. Repeat required.
- Owned schema inventory unchanged after run (`scripts/ci/schema_inventory.py p22_t58_results --diff .../before-tests.json`, exit 0). An initial inventory invocation used the wrong CLI argument order and inspected a nonexistent schema; corrected before drawing conclusions.
- Added regression ownership: `tests/models/test_data_retention.py`, `tests/privacy/test_prune_log_privacy.py`: extend dependency doubles with optional Tenant lookup; add independent override coverage without weakening existing assertions.
- Added real service/route tests for settings persistence, denied nonmanager/CSRF, invalid input, tenant context, and delete confirmation/CSRF. Protected drawer refresh against a response for a dialog the user already replaced.
- Delegate's owned OpenCode parent/tester sessions removed. Raw scratch logs remain task-owned until durable evidence and final cleanup.

- Migration cycle on isolated `p22_t58_results`: upgrade from metadata-created dev baseline `0167` passed; downgrade with a configured synthetic override refused as intended; after clearing that owned override, downgrade to `0167` and re-upgrade passed with one candidate head. No public/shared schema writes.
- Added `tests/unit_web/test_p22_t58_result_controls.py` to owned paths for rendered confirmation and RBAC gating in both result modes.

- Candidate `33ac6f20` extended run: 42 passed / 5 failed, 18 passed subtests, 1 warning; targeted diagnostic: 1 passed / 5 failed. New form fixture omitted required sentiment/coverage fields (corrected); nullable override key now omitted from legacy prune receipts unless explicitly configured. Old privacy/wiring fixtures also fail on unchanged communication cleanup warning/result fields; baseline confirmation still required (OpenCode provider failed without verified baseline results).
- Owned added paths: `tests/unit_web/test_p22_t58_results_browser.py`, `docs/phases/p22-universal-tasks.md`. Chromium scenarios exercise real template/JS confirmation and in-place refresh with simulated HTTP; not live-server browser evidence. Settings plan label distinguishes the action-audit retention quota from the separately configured analysis/raw policy (source: ActionAuditEventManager and offboarding consumers).
- Post-run schema inventory matches before-tests; synthetic `plan-*` workspace/user counts both zero.

## Resume point (not READY)

- Frozen implementation SHA: `54a3ed76eee5c7b794012242f25764d1353e590a`; branch/worktree above. No solution push, merge, runtime deployment or public migration performed.
- Final syntax/style on that revision: compileall for changed application/migration/new test modules, `node --check app/static/js/task-results-modal.js`, Black `--check --line-length 120`, isort `--check-only --profile black --line-length 120`, and `git diff --check` all exit 0. Black checked 14 files. These checks do not replace functional evidence.
- Final functional batch has **no verified execution result**: OpenCode build→V2 tester returned terminal upstream Internal server errors twice (one allowed provider retry), no pytest command status/counts. Build exit 0 is not a test pass. All owned OpenCode dialogues/children were stopped/deleted. No independent audit attempted while required checks remain incomplete.
- Re-run through the configured test route after provider recovery:

```sh
DB_TEST_SCHEMA=p22_t58_results scripts/ci/focused_tests.sh \
  tests/planner/test_p22_t58_result_deletion_db.py \
  tests/planner/test_p22_t54_task_results_db.py \
  tests/unit_web/test_p22_t54_task_results_modal.py \
  tests/unit_web/test_p22_t43_settings_cleanup.py \
  tests/unit_web/test_p22_t58_result_controls.py \
  tests/unit_web/test_p22_t58_results_browser.py \
  tests/models/test_data_retention.py \
  tests/privacy/test_prune_log_privacy.py --tb=short
```

- Baseline verification still missing: in primary `4fd1ef57` (read-only), `.venv/bin/python tests/models/test_data_retention.py` and `.venv/bin/python tests/privacy/test_prune_log_privacy.py`. Both are source-isolated; provider failures yielded no authoritative baseline test result. Candidate's unchanged communication sweep causes legacy doubles to log staged retention warnings / include `messages_deleted`; do not weaken those assertions or claim baseline-confirmed failures without running the baseline.
- Assigned DB recipe/state: localhost:5432/social_manager, exclusively owned `p22_t58_results`, revision `p22t58_result_retention`. Built from primary dev `0167` metadata using `DB_TEST_SCHEMA=p22_t58_results python -m scripts.setup_test_db`, then truthful owned-schema baseline stamp `0167` and candidate upgrade with `DB_SCHEMA=p22_t58_results`. It was absent before this task; no shared schema bootstrap/reset/stamp was performed. Shared `test_schema` is drifted and remains untouched.
- Schema remains reserved for the pending retest. Last catalog inventory matches before-tests and synthetic `plan-*` tenant/user counts are zero. Local owned setup/cycle scripts and redacted reports are under `.agents/tmp/p22-t58/` (not committed). Raw OpenCode logs are removed after recording this durable summary. On completion, drop only the owned isolated schema and compare its absence to initial inventory; preserve public and shared schemas.
- Remaining acceptance: final PostgreSQL/UI/browser batch, verified comparison of old prune failures against baseline (or real corrections), independent audit, owner integration/publication choice under COLLABORATION Acceptance, and owned artifact cleanup. Keep ROADMAP IN_PROGRESS.

## Verified candidate and independent-review handoff

- Feature source revision: `14fddd96afe476c034c972db705a9550df18e8f2` (application/test/migration files identical to `54a3ed76`). Native OpenCode V2 `free-pi` / `free-pi/deepseek-v4.1-flash#medium` completed the feature gate: exit 0, **31 passed**, 1 warning, 58.85s. No required feature failure or skip.
- Exact required feature command:

```sh
FOCUSED_TAIL=40 DB_TEST_SCHEMA=p22_t58_results scripts/ci/focused_tests.sh tests/planner/test_p22_t58_result_deletion_db.py tests/planner/test_p22_t54_task_results_db.py tests/unit_web/test_p22_t54_task_results_modal.py tests/unit_web/test_p22_t43_settings_cleanup.py tests/unit_web/test_p22_t58_result_controls.py tests/unit_web/test_p22_t58_results_browser.py tests/models/test_data_retention.py::PruneWiringTests::test_workspace_overrides_are_independent_and_can_extend_server_window
```

- Expanded eight-file command (same source): exit 1, **47 passed, 4 failed**, 18 passed subtests, 1 warning, 27.59s. All four failures are baseline issues: old source-isolated prune doubles include the real communication cleanup import, which logs an extra staged warning and adds `messages_deleted` to the receipt. Baseline primary `23ba569c` differs from `4fd1ef57` only in registry/card/CSS, not prune code. Retention baseline `.venv/bin/python tests/models/test_data_retention.py`: 13 run, 12 passed, 1 failed (`test_analytics_failure_is_reported_privately_and_not_as_zero`, warning count 2 != 1). Corrected privacy baseline `PYTHONPATH=. .venv/bin/python tests/privacy/test_prune_log_privacy.py`: 7 run, 3 failed (close/success unexpected staged warning, sweep extra `messages_deleted`). Candidate has those same failing assertions; no old assertion was weakened or expectation changed. The earlier baseline command without PYTHONPATH was a launcher error, not baseline validation.
- Route correction: free-pi is a configured native child, not an executable. Earlier `command -v` checks incorrectly classified it unavailable. Native free-pi completed both current suites and corrected baseline; no provider failure is counted as a test pass.
- Evidence mapping: manual deletion/isolation/shared data and history → `task_result_deletion.py` → first four PostgreSQL tests; confirmation/CSRF → delete-route PostgreSQL test and rendered controls; persisted separate windows and manager/CSRF denial → settings PostgreSQL test; independent age windows/default inheritance/tenant denial → retention PostgreSQL tests and prune override unit; drawer submit/HTML validation/in-place refresh → four Chromium cases in `test_p22_t58_results_browser.py` (real templates/JS, simulated HTTP); migration → recorded upgrade/refused populated downgrade/empty downgrade/re-upgrade cycle. Browser evidence does not certify the currently running localhost server.
- Full scope remains deletion of analysis results or collection-only raw data plus settings and automatic policy enforcement; no narrowing of implementation was used to obtain the clean feature gate. Expanded known-baseline failures remain recorded above.
- This handoff changes documentation/registry only after the tested revision; reviewer must verify `git diff 14fddd96 HEAD -- app tests migrations` is empty. Source check results remain applicable; no further code edits before review.
- Independent verdict still required. Do not merge/push solution or apply public migration; owner publication/integration choice remains pending under COLLABORATION Acceptance. Foreign primary CSS changes preserved.

## Ownership correction required before acceptance

- Independent reviewer route native free-pi exceeded the scoped turn cap without a verdict. The coordinator stopped the parent (exit 130), preserved [diagnostic](../../audit/p22/p22-t58.md) and verified parent/child removal. This is not ACCEPTED or a completed independent source verdict.
- Mechanical review found a substantive issue in `task_result_deletion.py`: absent references in surviving TaskRun JSON do not prove exclusive ownership of an AIAnalytics/CollectedItem row. Data can predate the task, come from source-only or legacy collection, or have lost a reference through history compaction. The first synthetic raw deletion test seeded a provenance-free row, so it did not prove safe attribution.
- Return local registry to IN_PROGRESS. No solution publication, merge, runtime or public schema change occurred. Required feature gate remains recorded as 31 passed on unchanged source; it is insufficient to establish the missing ownership invariant.
- Next implementation slice: establish explicit first-producer provenance through the canonical worker/persistence path; preserve unattributed historical/cache rows and rows needed by other task/source consumers; physically reclaim only attributable unshared data. CollectedItem.run_id is a Job identity and can supply proof only when it matches the task's producing Job, never merely a JSON ref. AIAnalytics needs equally trustworthy first-producer provenance (never overwritten when a cached/shared row is reused). Do not use timestamps or absence of JSON references as an ownership heuristic.
- Extend regression evidence with pre-existing/source-only content linked through cached task inputs (must survive physically while its task result is removed), actual attributed producer deletion (must be reclaimed), cached/shared references and history compaction. Keep existing assertions for deletion of genuinely owned content; correct fixtures to model actual production provenance rather than weakening deletion assertions.
- Record any added model/worker/manager/migration ownership paths before editing. Update the placeholder migration as needed, rerun its isolated cycle and affected PostgreSQL/UI/browser checks on the final source, then obtain a fresh independent verdict. Task scope remains the original deletion plus settings/enforced retention; this correction is not a request to replace deletion with hiding all data.
- Assigned `p22_t58_results` remains reserved for the next implementation/check cycle, with catalog unchanged and synthetic records absent after successful gate; other schemas and primary CSS/registry work remain foreign. No provider blocker is currently asserted: native free-pi route works.

## Provenance implementation ownership

Additional owned paths: `app/models/analysis/ai_analytics.py`, `app/models/managers/ai_analytics_manager.py`, `app/services/ai/analyzer.py`. Existing owned migration, deletion service and PostgreSQL test file also change. Plan: record an exclusive producing Job on newly created analytics, clear attribution on a write from another/unknown producer, never claim an existing cache row; raw rows already retain first-producing Job via ON CONFLICT DO NOTHING. Require task Job match plus no other canonical/legacy source consumers before physical deletion. Lock source rows when checking source bindings so concurrent binding publication cannot race reclamation. Historical/unattributed results detach from this task and remain available to their source/other consumers until workspace retention expires. Rollback: revert task commits before deployment; no public apply.

- Additional owned admin path: `app/admin/view_modules/analytics.py` excludes the server-managed producer field and clears attribution when an operator edits an analysis outside its producing execution.

- Provenance source checkpoint `0e4f792e`: expanded targeted command through native free-pi completed exit 1, 49 passed / 11 failed (7 ordinary nodes + 4 image/video privacy subtests), 9 passed subtests, 1 warning. New deletion/provenance PostgreSQL cases and original feature/UI/browser cases passed. Newly included old relevance/privacy tests require baseline comparison before attribution. Their expectations are unchanged.
- Revised migration cycle: old applied placeholder was truthfully downgraded using owned detached baseline worktree `/private/tmp/social-P22-T58-cycle-base` at `caad779b`; current migration upgraded `p22_t58_results` and passed configured-policy refusal / empty downgrade / upgrade. Updated inventory `before-provenance-tests.json` matched post-run exactly and synthetic plan-* tenant/user rows were 0/0.
- Baseline target now reserved: `p22_t58_provenance_base` in localhost:5432/social_manager, absent before setup (empty catalog inventory verified), created from caad779b metadata and seeded by setup_test_db without reset or public/shared writes. It has no new analytics provenance field. Baseline code for analyzer/manager is exactly pre-correction; schemas/worktrees are owned and must be removed after evidence is durable.

## Corrected ownership gate and revised review handoff

- Exact candidate code `9a34f5aff24cac203ff6627d9cc9e841cc2189dc` (docs-only child of `0e4f792e`): configured OpenCode V2 tester completed the required feature command previously listed plus the new provenance regressions, exit 0, **35 passed**, 1 existing SQLAlchemy warning, 31.02s. Native free-pi first returned HTTP409 active-session quota before tools; Perch remained unsigned, so the declared tester fallback ran. No unavailable route is counted as validation.
- Newly broadened analyzer tests baseline: caad779b in owned baseline worktree/schema, exact command `FOCUSED_TAIL=140 DB_TEST_SCHEMA=p22_t58_provenance_base scripts/ci/focused_tests.sh tests/collection/test_relevance_filter.py tests/privacy/test_analyzer_schema_warning_privacy.py --tb=short` completed exit1, 14 passed / 11 failed (7 nodes +4 subtests), 9 passed subtests, 1 warning, 2.43s. These are the identical failure identifiers and roots seen in the expanded candidate run: relevance confident_meaningful/filter_off_by_default report output_validation_failed, missing_model_fields reports no_validated_output; image/video privacy reports stage None, reported_errors 1 instead of0, and corresponding derived/hostile subtests. No old assertion was edited to obtain a pass.
- Producer-populated downgrade probe on owned p22_t58_results: inserted only a synthetic Source/analysis with producer_job_id, attempted actual Alembic downgrade to0167, observed exact refusal `Clear analysis producer attribution before downgrade`, deleted the owned Source/analysis and verified no probe row remains. First launch without PYTHONPATH was a pre-import launcher failure; corrected `PYTHONPATH=. ... producer_downgrade_probe.py` passed. Tenant-policy refusal and empty downgrade/re-upgrade already passed on the revised migration.
- Parent verified both post-run catalogs against before-provenance-tests/provenance-base-before snapshots with exit0. Both schemas have zero synthetic plan-* tenant/user rows; producer probe cleanup verified. All OpenCode children/parents from tests removed. Parent build exited130 during redundant postflight API retry after actual child commands had finished; child shell exit/counts above are authoritative.
- Source corrections: new analytics producer_job_id is stamped only on creation by analyzer's producing Job; update from another or unknown writer clears it and reuse never reassigns it; admin form cannot set it. Manual deletion requires matching task Job identity, keeps unattributed rows, locks Source while checking surviving canonical/legacy bindings, and keeps bot-action/digest evidence. Raw first-producing Job is retained by existing ON CONFLICT DO NOTHING. Tests now seed genuinely new raw content after real Job admission and save genuinely new analysis through actual analyzer persistence. Historical source rows and compacted other-task consumer references are separate regressions and must survive physically.
- Application/test/migration content is unchanged since the successful gate. Next commit changes evidence/registry only; independent reviewer must verify the empty source diff from9a34f5af. Supersedes the original unproven ownership inference; independent acceptance still pending. No solution push/merge/public apply is authorized or performed.

## Post-merge reconciliation with dev (`1040f360`)

- Merged `dev` (`d00db7ff`) into `feat/p22-t58-results-retention` at `1040f3602d0286bf8fec3f45f2a48609175e20ac`. Resolved conflict in `app/static/js/task-results-modal.js` by preserving `dev`'s `loadResultsPartial`, `loadLazyEngagement`, `toggle` listener, and `modalEditLink` alongside P22-T58's `[data-task-results-delete]` submit handler; `node --check app/static/js/task-results-modal.js` passes.
- Single Alembic head on merged branch: `['p22t58_result_retention']` (chained on `0167`).
- Focused verification on `1040f3602d0286bf8fec3f45f2a48609175e20ac` (`test-runner` subagent, `flash`): `cd /private/tmp/social-P22-T58 && FOCUSED_TAIL=40 DB_TEST_SCHEMA=p22_t58_results scripts/ci/focused_tests.sh tests/planner/test_p22_t58_result_deletion_db.py tests/planner/test_p22_t54_task_results_db.py tests/unit_web/test_p22_t54_task_results_modal.py tests/unit_web/test_p22_t43_settings_cleanup.py tests/unit_web/test_p22_t58_result_controls.py tests/unit_web/test_p22_t58_results_browser.py tests/models/test_data_retention.py::PruneWiringTests::test_workspace_overrides_are_independent_and_can_extend_server_window` → exit `0`, **35 passed**, 0 failed, 0 skipped, 1 warning in 46.07s; `git diff --check` exit `0`.
- Post-run `p22_t58_results` synthetic `plan-*` tenant/user counts: `(0, 0)`.
- ROADMAP row set to `READY`; next commit updates this card only (`git diff 1040f360 HEAD -- app tests migrations` empty). Ready for independent audit.

## Audit corrections and re-verification (`44d803cb`)

- First independent review on `6bf30031` (`agy/auditor` `flash` fallback after `perch` not signed in, `free-pi` spare-capacity retries, and OpenCode `tokenrouter` >8m stall) returned `CHANGES_REQUIRED`:
  1. `app/web/templates/web/_task_results_content.html:37`: gate destructive control by mode-matching content (`(mode == 'analysis' and conclusions) or (mode == 'collection' and collected_items)`).
  2. `app/services/workspace/task_results_view.py`: require `plan_info["is_collect_only"]` in `can_delete_results` for `mode == "collection"`.
  3. Added regression coverage in `tests/unit_web/test_p22_t58_result_controls.py` and `tests/planner/test_p22_t58_result_deletion_db.py::test_collection_fallback_without_collect_only_plan_hides_delete_control`.
- Focused verification on `44d803cb5c616234577b0118f039350f170c153f` (`test-runner` subagent, `flash`): same 7-target `focused_tests.sh` command on `DB_TEST_SCHEMA=p22_t58_results` → exit `0`, **36 passed**, 0 failed, 0 skipped, 1 warning in 34.08s; `git diff --check` exit `0`; `p22_t58_results` synthetic `plan-*` counts `(0, 0)`.
- Next commit updates this card only (`git diff 44d803cb HEAD -- app tests migrations` empty); ROADMAP remains `READY` for fresh independent audit.
