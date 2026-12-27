# P22-T157 — Storage inventory after AgentTask cutover

Source inventory at the T157 claim `2871134501d231c636b5584691b07e3a2eab74b7`.
No database/catalog was opened, and this does not authorize DDL, cleanup,
restart, delivery or replay. See [T157](p22-t157.md) and the
[T101 closeout](p22-t101.md).

## Distinguish revision from physical schema

[Alembic 0189](https://github.com/Starck43/social-media-ai/blob/59677ed1ec010814f0c123bf0890902ce30d17fd/migrations/versions/0189_p22t101_social_sources.py)
locks and renames `sources` to `social_sources`, preserving relation OID,
attached constraints/triggers, rows and grants, and adapting the old
`guard_task_binding` function and existing catalog registration. **0189
alone does not drop AgentTask.** T101's separately authorized
[retirement](../../../scripts/migrations/schedule_retirement.py) drops
`agent_task_sources` and `agent_tasks` with RESTRICT only after checking
named constraints and links, stalled work, referential inventory and
platform access. It does not drop `maintenance_schedules`. The five
validated null seals and rewritten routines are evidence of that separate
step; do not infer them from `alembic_version`. Conversely, an ORM-based
fixture bootstrap is not a faithful copy of either production profile.
[The T101 card](../../archive/tasks/p22-t101.md#final-focused-checks)
distinguishes pre-switch, retirement and restored evidence. Runtime startup
[checks retired storage](../../../app/core/database.py), but startup
success is not full catalog or data parity.

## Residual objects expected from the tracked contract

The FK names below identify **old** inbound constraints which the
retirement script removes, not constraints to remove again. The sixth
inbound FK, `agent_task_sources_agent_task_id_fkey`, disappeared with
its table; its outbound source link and attached historical binding
trigger are not a canonical source relation. The exact pre-cutover
inventory and routine-lead checks live in
[inspect_legacy_tasks.py](../../../scripts/inspect_legacy_tasks.py).

| Relation / residual field | Expected constraints, indexes and fences | Current dependency or disposition |
|---|---|---|
| `jobs.agent_task_id` | Old `fk_jobs_agent_task` replaced by `t101_jobs_without_schedules`; `idx_jobs_agent_task_id` remains. `maintenance_admission_fence` invokes rewritten `fence_maintenance_schedule`. | [Job ORM](../../../app/models/scheduling/job.py), [claim capture](../../../app/jobs/claim_outcomes.py), [claim/settlement](../../../app/models/managers/job_lifecycle.py) still use the field as negative identity/fencing and prevent stale references from inheriting runs. Keep canonical `task_run_id` tenant FK/index, initiator, attempt, receipts and recovery. |
| `social_sources.owner_task_id` | Old `fk_sources_owner_task_id` replaced by `t101_no_owner`; `ix_sources_owner_task_id` keeps its old name. `ck_source_lane_lifetime` and lane/workspace triggers remain; `a_t101_retired` rejects a non-null owner before other checks. | [Source ORM](../../../app/models/collection/source.py) still separates shared selectors from private/disabled holdings. Leave the `owner_card_id`, `lane_private`, access predicates, history and credential principal alone. No inference that a null legacy owner means a source is public. |
| `bot_actions.agent_task_id` | Old `fk_bot_actions_agent_task_id` replaced by `t101_no_action`; `ix_bot_actions_agent_task_id` remains. | [Action ORM](../../../app/models/actions/agent_action.py) makes the field read-only. The [manager](../../../app/models/managers/bot_action_manager.py) still handles retained approval/action evidence. No bulk deletion or change of approval. |
| `digest_runs.agent_task_id` | Old `fk_digest_runs_agent_task` replaced by `t101_no_run`; `uq_digest_agent_task_period` remains distinct from native receipt identity. | [DigestRun ORM](../../../app/models/notifications/digest_run.py) and the [manager](../../../app/models/managers/digest_run_manager.py) retain attribution. Keep run/results/delivery history and the no-replay boundary. |
| `digest_subscriptions.schedule_id` | Old `digest_subscriptions_schedule_id_fkey` replaced by `t101_no_subscription`, while `NOT NULL` and `uq_digest_subscription_schedule` remain in the tracked definition. This implies no admissible rows on the sealed profile, **not** permission to remove them in another profile. | [Subscription ORM](../../../app/models/notifications/digest_subscription.py) retains task/workspace binding, native cursor and child batch/occurrence history; [subscription services](../../../app/services/digest/subscriptions.py) and [native custody](../../../app/services/digest/native_custody.py) straddle the retained contract. |
| `digest_subscription_occurrences.schedule_id` | 0179 non-null snapshot, not a FK back to AgentTask. Preserve occurrence primary Job key, scoped subscription FK, and `uq_digest_subscription_occurrence`. | [0179](https://github.com/Starck43/social-media-ai/blob/59677ed1ec010814f0c123bf0890902ce30d17fd/migrations/versions/0179_p22t98_native_digest.py), [occurrence model](../../../app/models/notifications/digest_subscription.py), [native subscriptions](../../../app/services/digest/native_subscriptions.py). T101's reviewed disposition requires zero occurrences; no assumption about another fixture or restored profile. |
| `maintenance_consents.schedule_id`, `maintenance_schedules.legacy_id` | `ix_maintenance_consent_current`, `uq_maintenance_legacy`, `uq_maintenance_workspace_name`, filtered `ix_maintenance_due`; consent validation and append-only/no-truncate triggers from 0178. Consent's integer scope is not an AgentTask FK. Cursor `legacy_receipt` / `legacy_consent_id` are history, not execution aliases. | [Maintenance ORM](../../../app/models/scheduling/maintenance.py), [0178](https://github.com/Starck43/social-media-ai/blob/59677ed1ec010814f0c123bf0890902ce30d17fd/migrations/versions/0178_p22t97_schedule_identity.py), [maintenance runtime](../../../app/tasks/maintenance.py) and [payer](../../../app/services/billing/maintenance_payer.py). Preserve independent cursor and actor, consent, payer and last-job evidence regardless of an obsolete lookup. |
| `task_billing_payers.agent_task_id` | Non-null integer, `ck_task_billing_payers_identity`, `uq_task_billing_payers_consent`, `ix_task_billing_payers_current`; `a_t101_retired` denies insert; rewritten `check_task_billing_payer_consent` refuses; immutability is not removed. | [Billing ORM](../../../app/models/billing/billing.py), [payer service](../../../app/services/billing/payer.py). T101 requires no rows for reviewed physical disposition; never generalize to a retention policy for other stored history. |
| `llm_attempts.agent_task_id`, `llm_dispatch_receipts.agent_task_id`, `personal_llm_dispatches.agent_task_id` | Nullable historical integers, no new AgentTask FK. Receipt and personal dispatch inserts carrying a legacy ID hit `a_t101_retired`. `personal_llm_dispatches.b_t101_receipt` invokes `t101_check_receipt` and refuses legacy receipt attribution for the same tenant/dispatch; already-present guards remain. | [Attempts](../../../app/models/llm/llm_attempt.py), [dispatch receipts](../../../app/models/llm/llm_dispatch_receipt.py), [personal dispatch](../../../app/models/billing/dispatch.py) remain immutable audit/settlement identities, not authority to relaunch. T101 expected zero linked rows. Preserve payer and historical receipt reads; do not replace non-task account, actor, membership or probe validation. |

The source-side `guard_workspace_ownership` invokes the rewritten
`guard_task_binding` (tenant immutability; no vanished-table lookup).
The `preserve_source_lane` guard is distinct. The other rewritten
functions are `fence_maintenance_schedule`, `check_task_billing_payer_consent`
and `check_personal_llm_dispatch_account`; the dispatch guard keeps its
original non-task validation prefix. `t101_refuse_legacy` is shared by
the four per-relation `a_t101_retired` triggers on source, task payer,
LLM receipts and personal LLM dispatches. A function without the retired
table name in its body can still implement a legacy-related live fence.
The [pre-retirement guard definitions](../../../scripts/schema_guards.py)
are retained for historical fixtures; they are not a script to reapply
to a contracted database. Include unchanged baseline constraints and
index definitions from the [baseline](https://github.com/Starck43/social-media-ai/blob/59677ed1ec010814f0c123bf0890902ce30d17fd/migrations/versions/baseline_0118.sql)
and [private-lane migration](https://github.com/Starck43/social-media-ai/blob/59677ed1ec010814f0c123bf0890902ce30d17fd/migrations/versions/0176_p22t96_private_lanes.py)
in actual catalog comparison. The observed owner environment, OIDs, grants,
operator objects, non-null counts, unmigrated extensions and any external
SQL consumers are **unknown** in this source-only report.

## Coordination holds

- [T85](../../tasks/p22-t85.md): keep per-workspace disposition,
  outstanding anchored intents and uncertain outcomes, one poller/claimant,
  principal/payer/consent and reversal evidence for retained maintenance.
  No replay, “mark successful”, silent fixture discard or writer switch.
- [T105](../../tasks/p22-t105.md): operational private VK SEARCH remains a
  separate hold. Preserve exact private source/credential principal,
  owner mapping, cursor/receipt lineage, no default expansion to “all
  sources”, no OAuth or provider activation, no claim of live cutover.
- [T98-F7](../../archive/tasks/p22-t98-f7.md): protect digest subscription and
  occurrence/delivery dedupe, prior authorization, deletion/privacy and
  billing evidence. No manual sending, copying destinations or payloads,
  activation or lifetime extension by cleanup. Delivery remains paused.
- Historical procedures, tests and reversal need the old mapper/DDL.
  Keep [retire_schedules.py](../../../scripts/retire_schedules.py),
  [inspection](../../../scripts/inspect_legacy_tasks.py),
  [baseline](https://github.com/Starck43/social-media-ai/blob/59677ed1ec010814f0c123bf0890902ce30d17fd/migrations/versions/baseline_0118.sql) and
  [historical test adapter](../../../tests/shared/legacy_schedules.py)
  unless reviewed under a separate fixture lifecycle. A code grep alone
  is not evidence that historical storage may be dropped.

## Owner-local non-destructive reconciliation (not executed)

1. **Identify, don't infer.** Resolve the expected host/socket, database,
   exact schema, test role and separation from working/public. Stop on
   aliases or ambiguity. Using an owner-approved read-only transaction
   with finite statement/lock timeouts, fingerprint each schema's
   `alembic_version`, `pg_class`/`pg_attribute`, `pg_constraint`
   (`convalidated`), `pg_index`, `pg_trigger` (`tgenabled`),
   `pg_proc` (`pg_get_functiondef`), `pg_depend`, RLS, object/sequence
   ownership and grants. Check expected non-null counts and run/hold
   counts separately without returning content, credentials or recipients.
   Report both the historical and retired shapes if the fixture matrix
   needs both. Stop on any mismatch rather than manufacture missing
   data, drop a dependency or stamp over drift.
2. **Backup before any write is considered.** With separate local
   authorization, create an owner-controlled backup of the test schema,
   affected grants/roles and dependent fixtures; verify a restore into a
   different disposable, private socket-only cluster. A backup that has
   not been restored is not rollback evidence. Record exact build,
   Alembic version, schema fingerprint and row/permission checks. Never
   export working data to Cloud or use real provider keys.
3. **Rehearse on the copy only.** Keep the historical matrix and a
   separate canonical retired profile. Check clean install, populated
   actual-0189 restore/upgrade, drift refusal, rollback/restore, ordinary
   authorized and unauthorized access, and historical rows unchanged.
   For any future approved DDL compare all retained rows/ACLs, cursor and
   receipt keys; use checked guards and RESTRICT, not CASCADE. Include
   synthetic duplicates and unknown outcome, no queue polling, delivery,
   replay or enabling scheduled writers. A no-op or clean clone does not
   validate an in-place populated restore.
4. **Shared target stays unchanged in T157.** Point scoped tests only
   at the disposable target (the repo's
   [test redirect](../../../scripts/setup_test_db.py) and
   [schema assertion](../../../tests/support/schema_guard.py) are extra
   checks, not proof of endpoint identity). Never reset, bootstrap or
   truncate shared `test_schema`; never change working/public. Stop if
   backups, fixture retention/access, reviewed identities, uninterrupted
   drain or coordination cannot be proven. Any subsequent shared
   reconciliation is a separate local owner decision with exact target,
   evidence, reviewed diff and tested reversal.
