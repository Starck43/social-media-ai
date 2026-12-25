# P22-T101 historical storage inventory

Pre-switch observations and transition checklist. See the [current contract](../product/TASK_AUTOMATION.md#target-storage).

## What actually exists today

Measured on `84fe887c` (`origin/dev`), not from the plan.

| Fact | Evidence |
| --- | --- |
| The create form takes 67 `Form(...)` parameters in one signature. | `app/web/task_create_routes.py:45` onward |
| `AgentTask` is still the live scheduling row: 491 references under `app/`. | `grep -rn AgentTask app --include=*.py` |
| A service still writes an `AgentTask` directly on schedule setup. | `app/services/social/brief_schedule.py:315` |
| The web layer renames `collect` to `analyze` to hide the mismatch. | `_normalize_web_job_type`, `app/web/task_forms.py:63` |
| The type list is a job list, not a product list. | `JobType`: collect, digest, prune, analyze, learn, reflect — `app/types/enums/job_types.py` |
| `AgentTask.payload` is untyped `JSON`, so nothing can validate a task. | `app/models/scheduling/agent_task.py` |
| The canonical side is built: `tasks`, `task_plan_revisions`, `task_bindings`, `task_triggers`, `task_runs`, `legacy_task_ids`. | `app/models/planner/{canonical_task,execution_plan,task_run,legacy}.py` |
| Plan publication exists as a service and **has no caller in `app/`** — every reference is a test. | `ExecutionPlanService.publish`, `app/services/task_execution_plans.py:271` |
| Plan validation refuses every kind except social and mail. | `Binding.selection()`, `app/services/execution_plan_contracts.py:45` (`:52` for the path) |
| Plan validation defines steps for seven operations, all social or mail. | `OPERATIONS`, `app/services/execution_plan_contracts.py:94` |
| The resource resolver is **already more general than the plan contract**: it resolves social, paired root, and every connection-backed kind (mail, disk, portal). | `resolve_task_resource`, `app/integrations/task_resources.py:135` |
| The catalog declares 11 capabilities over 5 resource kinds, but not every provider has one. | `CAPABILITIES`, `app/integrations/catalog/task_capabilities.py` |
| A typed collection-intent module already exists and parses a payload block deterministically. | `app/services/collection/intent.py` (`CollectionIntent`, `parse_collection_intent`) |
| Target inputs are already declared per analysis type, not per form. | `PAYLOAD_PARAMS`, `app/services/ai/param_registry.py:33` |

So the gap is narrow and specific. The identity, revisions, admission, run receipts and the
resolver are done. Missing are: a typed parameter model, an operation for any kind other than
social/mail, a publisher callable from a surface (T24), and one writer identity for automation.

## `AgentTask` columns: what the canonical path already owns

Classification of the live columns against `Task`, `TaskPlanRevision`, `TaskBinding`, `TaskTrigger`,
`TaskRun` (all present on `origin/dev`):

| `AgentTask` column(s) | Canonical owner today | Class |
| --- | --- | --- |
| `tenant_id` | `tasks.tenant_id` | duplicate |
| `name` | `tasks.title_encrypted` (via `legacy_task_ids` alias) | duplicate |
| `cron_expr` | `task_triggers.cron_expression` + `timezone_name` | duplicate |
| `is_active`, `next_run_at` | `task_triggers.enabled` / `next_due_at` | duplicate |
| `last_run_at`, `last_status`, `last_error` | latest `task_runs` row (`status`, `result`, receipt) | derivable |
| `job_type`, `payload` | `task_plan_revisions.definition_encrypted` (typed, immutable) | superseded |
| `sources` (`agent_task_sources` M2M) | `task_bindings` (typed, per revision) | superseded |
| `agent_scenario_id` | `Step.scenario_id` pinned in the revision | superseded |
| `dry_run` | `ExecutionPlan.dry_run` | duplicate |
| `trigger_type`, `trigger_config`, `action_type`, `rate_limit_per_hour`, `cooldown_seconds` | `LegacyEffects` can preserve configuration in a revision. The canonical worker rejects these plans with `unsupported_execution_effects`. Keep the legacy executor and action guards until parity is proven. | partially superseded |
| `launch_key`, `launch_fingerprint`, `launch_job_id` | `TaskRun` manual-intent key (`uq_task_run_manual_intent`, `uq_task_run_initial_job`) | superseded |

The approved transition proceeds in stages:

1. **Expand (already done).** Canonical tables exist beside `agent_tasks`; `legacy_task_ids`
   carries the alias namespace. No JSON column changes and no data copy.
2. **Single writer per surface.** New canonical surfaces publish revisions and triggers.
   On 0175, runtime startup provisions missing system defaults as maintenance cursors with inactive
   identity aliases in a single workspace transaction. Existing schedules retain their owner.
   Other writers include digest subscriptions, social briefs, analysis creation,
   compatibility projection, schedule admission and lifecycle updates. Transferred system schedules use
   maintenance cursors with inactive aliases. The scheduler receipt identifies the original schedule
   for memory payer checks. Preserve the latest queue receipt across ordinary history cleanup.
   A first run requires both the last job ID and last run time to be null. Polling and payer checks require
   one matching scheduler admission at job creation and the expected payload. Before reversal,
   check the whole admission history for that job and stop on missing or ambiguous evidence.
   The admin queue opens on active and problem jobs. Full history is selectable. By default, successful
   empty reminder, outbox, approval, calendar and email polls expire after five minutes on the next
   cleanup pass. Explicit history policies take precedence. Audit retention follows the workspace plan.
   Each maintenance pass may expire up to 500 past-window scheduler admissions per workspace
   for retired jobs. It excludes current cursor receipts and jobs still on file.
3. **Freeze.** After full parity under [P22-T85](../tasks/p22-t85.md) — every automation reachable through the canonical publisher,
   schedules reconciled, single-dispatch verified — the legacy crons stop. Only then may a
   migration drop or freeze columns, and that needs explicit owner approval plus a tested rollback
   (re-enable the legacy writers from the alias map, restore `cron_expr` from `task_triggers`).
4. **Rollback.** Apply the [coordinated procedure](../tasks/p22-t85.md#coordinated-transition-and-rollback). Restore the first unconsumed occurrence only after reconciling receipts. A saved revision alone cannot authorize replay.

## Post-T101 documentation retirement

When [P22-T101](../audit/p22/p22-t101.md) and [P22-T85](../tasks/p22-t85.md) finish
dropping `agent_tasks`, `agent_task_sources`, and legacy compatibility writers,
update these active contracts in the same closeout PR so no active document
describes removed tables as current:

| Document | Required post-T101 update |
| --- | --- |
| `docs/product/TASK_AUTOMATION.md` | Convert `#target-storage` from transition target to current storage contract; move the `AgentTask` column-mapping and migration-stage history to `docs/audit/p22/p22-t101.md` or `docs/archive/`. |
| `docs/agent/MODELS.md` | Replace `agent_tasks` / `agent_task_sources` and `agent_task_id` entries with canonical `tasks`, `task_plan_revisions`, `task_bindings`, `task_triggers`, `task_runs`, `maintenance_schedules`, `digest_subscriptions`, `digest_subscription_batches`, `morning_brief_settings`. |
| `docs/agent/AGENT_TASKS_QUEUE.md` | Rewrite table/runner descriptions around `task_triggers`, `task_runs`, `maintenance_schedules`, and `jobs`; remove `AgentTask.last_status` and `agent_task_sources`. |
| `docs/agent/MODEL_DELETION.md` | Remove `agent_tasks` and `agent_task_sources` rows from the FK/CASCADE matrix and verify canonical `tasks` / `task_bindings` cascades. |
| `docs/agent/AI_PIPELINE_AND_PROMPTS.md` | Replace `AgentTask.payload` references with `TaskPlanRevision` / `ExecutionPlan` parameters and `TaskBinding` sources. |
| `docs/business/DIGEST.md` | Replace `agent_task_id` builder/idempotency rules with `digest_subscriptions` and `digest_subscription_batches`. |
| `docs/connectors/COLLECTION.md` | Replace `agent_task_sources` and `AgentTask.payload[...]` scope rows with `task_bindings` and `ExecutionPlan` filters. |
| `docs/platform/ADMIN.md` | Remove `AgentTaskAdmin` (`/admin/agent-task/list`) and `agent_task_sources` entries; document canonical admin views. |
| `docs/platform/CLI.md` | Replace `agent_tasks` / `agent_task_sources` command descriptions with canonical task/binding commands. |
| `docs/platform/TENANCY.md` & `docs/product/PRODUCT_PLAN.md` | Remove `agent_tasks` from the tenant-table list and replace the `AgentTask` role note with canonical `Task` + `TaskPlanRevision`. |

After updating those files, remove the temporary retirement banner from each
document and add an offline CI assertion rejecting `agent_tasks` and
`agent_task_sources` in active `docs/{product,agent,platform,connectors,business}/`.
