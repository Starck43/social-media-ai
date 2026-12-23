# Agent Tasks and Job Queue

> **Canonical task storage (P22-T101):** Legacy `AgentTask` / `agent_tasks` / `agent_task_sources` references below are retiring under [TASK_AUTOMATION](../product/TASK_AUTOMATION.md#target-storage). Build new features only on canonical `tasks`, `task_plan_revisions`, `task_bindings`, `task_triggers`, `task_runs`, `maintenance_schedules`, and `digest_subscriptions`.

Cron scheduling and background work are backed by **PostgreSQL**, not by Celery
or Redis. The runtime, worker and web app share the same tables:

| Process | Entrypoint | Responsibility |
| --- | --- | --- |
| runtime | `python -m app.runtime` | `tasks/runner.py` tick loop, `jobs` worker, and `channels/listener.py` agent chat loop |
| worker | `python -m app.worker` | claim and execute jobs |
| web app | ASGI lifespan | independently reap stale claims and apply Job history retention every five minutes |

The process split matters: heavy collection runs in `worker`, so a chat reply
is never blocked behind a long collection.

Under the [P22 target](../product/UNIVERSAL_TASKS.md), manual and scheduled launches share run admission. Jobs retain worker attempts and outcomes. Standalone maintenance jobs stay operator-only.

## Tables

- `agent_tasks` — one cron definition **and the reaction it produces**:
  `cron_expr`, `job_type`
  (`collect` | `digest` | `prune` | `analyze` | `learn` | `reflect`),
  `payload` (JSON): **selection keys (collect/analyze):** `cli_dates` (`start_date`/`end_date`), `tracked_users` (author filter, `platform:external_id`), `keywords_list` + `keywords_match` (`any`/`all`), `topics_list`, `brands`, `competitors`, `hashtags`, `influencer_names`; **operational keys (collect/analyze):** `force_refresh`, `force_reanalyze`, `analyze_inline`, `collect_before_analyze`; **read-path keys (digest):** `group_by` (`themes` | `sources` | `entities` | `intent` | `topic_chains`, default `themes`), `time_breakdown` (boolean, default `false` — enables per-date entries within each group), `period` (`day` | `week` | `month`), `scenario_id` (alias for `agent_scenario_id` override). The **`dry_run` column** (not payload) makes the task a rehearsal: collect fetches without staging or calling a model, analyze reports the selection only. **Task-owned collection (P5-T14):** `payload["collection"]` answers what/where/how much — `content_types` (`posts` | `comments`), `engagement_types` (`likes` | `reposts`), `limit`, `date_window`, mention `queries` with `queries_match` (`any` | `all`), `discovery` (the population: `queries` + `queries_match`, `people`/`communities`, `city` = the city the search is scoped to) and the comment/candidate caps. It is read on `collect` and `analyze` and dropped for `digest`/`prune`/`learn`/`reflect`; a task without the block keeps the legacy posts-only default. The scenario owns methodology and supported media only. See [collection plan](../audit/history/collection-plan-history.md).
- `agent_task_sources` — many-to-many between tasks and `sources`. A task's
  sources are linked here (not in `payload`); an empty set means all active
  sources. The `sources` relationship is loaded via `task.sources` (a list).
  **Task-owned query lanes (P5-T14):** a query source (`sources.owner_task_id`)
  belongs to one task. The web source list labels it with its task. An explicit
  link is required for collection. Task removal detaches and disables the lane
  so it cannot enter another task's all-active fallback automatically.
  [Collection CLI previews](../platform/CLI.md#collection-lanes) leave both
  sources and links unchanged. Both old `--apply` commands exit with code 3.
- `jobs` — the queue: `job_type`, `payload`, `status`
  (`pending` | `running` | `done` | `failed`), `run_at`, `locked_at`,
  `attempts`, `max_attempts`, `result`, `error`, `llm_cost` (USD spent by the
  job's LLM call — `learn`/`reflect`, NULL when none), plus `agent_task_id` when
  the job came from a task.

### Source-aware run admission

Explicit `collect`/`analyze` starts use `JobManager.admit_source_job`, not a
page-local check followed by low-level enqueue. Task starts (web, API, CLI/admin
and cron), one-off inline source collection, source analysis and detail retries
share this boundary. Active jobs are `pending` or `running` in the same workspace;
occupancy includes both job types, regardless of scenario/date-window differences.

Membership matches worker precedence: a present task's linked sources win over
payload source IDs; a task without links means all currently active workspace
sources. For taskless/deleted-task jobs use payload source IDs, or all active
sources when absent. Job/task/source queries are tenant-filtered and task links
are loaded in a batch, never once per active job. The source page's busy hint uses
the same manager projection; hiding a button is not the enforcement boundary.

Admission locks the existing owning Tenant row `FOR NO KEY UPDATE` and rechecks
occupancy before inserting in that same transaction. No table/column/migration,
Redis or process-local production mutex is introduced. The lock is short-lived,
not held through handler/LLM execution, and does not serialize work in different
workspaces. Lock order is workspace admission gate before task/staged-row locks;
task admission takes the gate before its existing Task lock, and manual retries
before resetting attempts. Reset/enqueue rollback together on a busy conflict.
Admission explicitly requires PostgreSQL READ COMMITTED isolation and fails
closed for transaction-wide snapshots that could miss a winner's inserted Job.
Real concurrent-connection validation on the owner's database remains required.

A collision raises `SourceJobBusy` with the existing Job, never a newly admitted
run. The web task modal can show that job with an informational message; API
explicit task runs return HTTP 409 (`source_busy`, `job_id`); direct/inline callers
do not claim or execute another task's job. A busy task does not change
`last_run_at`, `last_status`, `last_error`, `next_run_at` or `@once` activity. Cron
keeps its occurrence due and does not count a collision as an enqueue, so a
different scenario/task is not silently discarded or marked executed.

A task keeps at most one queued or claimed occurrence. Workspace-level job types
(`digest`, `prune`, `learn`, `reflect`) answer a scheduled tick that arrives while
their own earlier occurrence is still pending/running with the same busy receipt:
no duplicate row is inserted and `next_run_at` is not advanced. Source job types
already enforce this through the source conflict check.

A queued occurrence is a snapshot of the definition that existed at admission, so
it stops being valid when that definition changes. Saving a changed value for
`job_type`, `cron_expr`, `payload`, `agent_scenario_id`, `next_run_at`,
`trigger_type`, `trigger_config`, `action_type`, `rate_limit_per_hour`,
`cooldown_seconds` or `dry_run` removes its `pending` rows in the same transaction.
Replacing or adding linked sources does the same when the membership actually
changes. Saving the same value or the same source set preserves queued work; a
task is deactivated only when it transitions from active to inactive. Deleting a
task also removes its replaceable pending rows because the Job FK is
`ON DELETE SET NULL` — otherwise the occurrence would execute the removed task's
payload. The task's `running` and terminal rows stay as history. A pending row
whose previous attempt left an unconfirmed external outcome (`outcome_unconfirmed`)
is retained for review rather than dropped.

`AgentTask.last_status="queued"` is a historical trigger receipt, not proof that
a Job remains pending. The task list and detail page show a live queue/running
state only from a current pending/running Job; when that Job was invalidated,
the receipt remains visible as historical context.

Task definition and source-link mutations take the workspace admission gate
before locking task rows, in stable task order for multi-task operations. This
keeps a concurrent admission on one side of the edit and commits the task/source
change with stale-pending cleanup as one unit. Caller-owned sessions retain
commit and rollback ownership.

This is explicit-run deduplication, not a universal execution lock or a content
idempotency ledger. Low-level `JobManager.enqueue` remains available for durable
new-input wakeups (e.g. Telegram staging): coalescing new content into a running
batch that already selected its inputs could strand it. Already committed wakeup
jobs block an explicit repeat, but autonomous new-input admission is not serialized
by this explicit-run gate. No terminal history is cancelled/removed, no claim,
recovery/cancellation policy is weakened, and a running job is not stopped by a
source/task configuration edit. Existing ordinary result/hash dedup still applies.
Use the guarded method for new explicit source-run surfaces; never use a raw
insert or a page-level busy check as their only protection.

Remote checks exercise actual manager code with isolated dependencies, in-memory
transaction/lock doubles and PostgreSQL SQL compilation. They do not prove real
PostgreSQL locking, ASGI authorization, worker execution or database rollback.

### Clearing the queue (`/app/jobs`)

The page shows 50 rows per page and can delete one row
(`POST /app/jobs/{id}/delete`) or clear safe terminal history
(`POST /app/jobs/clear`).
Both are gated on `agenttask.delete` — the same right as the task delete on
`/app/tasks`, since the rows are the tasks' run history — plus CSRF and a
shared in-app confirmation dialog (no native browser `confirm()`).
The same component confirms queue cancellation and source/task deletion.
`web/base.html` includes `web/_confirm.html` once; `js/ui-confirm.js` intercepts
forms or submit buttons marked `data-confirm`, with optional
`data-confirm-title` and `data-confirm-label`. It resumes via `requestSubmit`
only after acceptance, preserving CSRF, workspace fields, validation and the
original submit button (including `formaction`/`formnovalidate`). Cancel, Escape
and backdrop dismissal do not submit; the dialog restores focus and scroll.

Bulk clear only removes ordinary terminal rows. Pending/running rows and
unresolved or review-required outcomes stay for explicit operator action. A
review-required row can be individually deleted after a stronger warning.
The clear flash says how many rows were kept.
- **One workspace at a time.** A superuser without a workspace selected is
  refused, rather than offered a "delete every job of every workspace" button.

Both handlers filter on `tenant_id` explicitly instead of relying on the
manager's tenant guard alone — the guard is what keeps the *page* honest, and a
mutation that trusted it alone would be one refactor away from deleting another
workspace's row.

### Queue health signals (`/app/jobs`)

Above the history the page shows an amber banner when the queue, in the page's
current scope and across all its rows (not only the last 50), has:

- **overdue pending** jobs — due (`run_at`) more than 15 minutes ago and still
  unclaimed, with the age of the oldest: the worker loop is stopped or busy with
  one long job;
- **stale running** jobs — `locked_at` older than 30 minutes, the
  `JobManager.reap_stale` default cutoff. Worker and web maintenance loops
  quarantine stale claims, so a row still `running` means maintenance is not
  reaching it; check the worker and web process health;
- **unconfirmed failures** — `failed` rows whose external outcome is unknown
  (`app/jobs/recovery_policy.py`); inspect them before any retry.

The signals are counts and whole minutes only; no payload, error text or
recipient is shown. They are read-only: nothing is requeued, reaped or alerted,
and there is no external notification yet.

## The reaction: when to look and what to do

A task answers "when to look" (`cron_expr`) and "what to do about a match"
(`trigger_type` + `trigger_config` + `action_type` + the guards). A **scenario**
answers only "how to analyse" — its interest, prompts, analysis mode and models.
They are separate because a scenario is reused across tasks: a rule stored on it
would change meaning every time a differently-scheduled task picked it up.

`app/core/triggers.py` is the single source of truth — each condition's name,
its config keys, its defaults, and a one-sentence `describe()`. The web task
editor, the sqladmin form, the agent's `task_list` tool and the analysis prompt's
`{trigger_condition}` all render from it, so a hint cannot describe a rule the
evaluator does not apply.

| Condition | Phase | Config | Notes |
| --- | --- | --- | --- |
| `KEYWORD_MATCH` | text | `{"keywords": [...], "match": "any"\|"all"}` | Whole-word, case-insensitive. Empty list = no filtering |
| `USER_MENTION` | text | `{"usernames": [...]}` | Names are matched literally, with or without `@` |
| `SENTIMENT_THRESHOLD` | analysis | `{"threshold": 0.0–1.0, "direction": "below"\|"above"}` | Reads `sentiment_analysis.sentiment_score` |

`TIME_BASED` and `MANUAL` were removed. The first was a no-op equal to NULL
(the schedule already lives on the task); the second made `should_act` always
return `False`, so actions never executed.

**"Phase" is honest about cost.** The `text` conditions decide from the raw post
without a model call — but in the current pipeline the analysis has already run
by the time `should_analyze` is called, so they do not save tokens today. They
decide whether to *act*, not whether to analyse. The UI says so rather than
implying a saving that does not happen.

A task with no `action_type` analyses and reports and never writes to a
platform; the guards (`app/services/social/guards.py`) are checked against the
**task**, so two tasks sharing one scenario get independent hourly budgets.

## How a run happens

1. `tasks/runner.py::tick()` selects active agent_tasks with
   `next_run_at <= now`.
2. For each, it inserts a `pending` job and advances `next_run_at` to the next
   cron occurrence. Deduplication is a side effect: advancing the task
   means the same occurrence cannot be enqueued twice.
3. `jobs/dispatcher.py::claim_next()` claims the oldest due job with
   `SELECT ... FOR UPDATE SKIP LOCKED` and flips it to `running`. Any number of
   workers can run this concurrently without double-processing.
4. The handler from `jobs/handlers.py` runs, then the job is marked `done` with
   its result, or retried: `attempts++` happened at claim time, and
   `JOB_RETRY_BACKOFF_SECONDS * 2**(attempts-1)` sets the next `run_at`.
5. `reap_stale()` quarantines stale `running` jobs as failed with an unconfirmed-
   outcome marker; it never replays them automatically. The worker emits one
   redacted warning with the quarantined count so operators can investigate.
   In the same transaction, each quarantined or attempt-budget-stopped job
   writes its task's `last_status=failed` and `last_error` (the marker), so the
   task list, task page and `/api/v1/tasks` stop showing `queued` or an older
   result for a run that died with its worker. A task whose last trigger or
   outcome is later than that attempt's start keeps the newer evidence.

Operator cancellation records a fenced `failed` transition, not proof that an
in-flight handler or external request stopped. New and existing rows with the
exact `Cancelled by operator` error are classified as unconfirmed outcomes: the
queue shows the review warning and does not offer its ordinary retry button.
Built-in automatic retention and bulk clear preserve these rows, including
attempt, result and cost evidence; late completion by the cancelled claim cannot
overwrite them. An operator can still delete a specific row after confirming the
strong warning; that manual deletion removes its evidence.

Job columns are merged into the handler payload by `execute_job()`, so handlers
receive `agent_task_id` and `job_id` alongside their own `payload` keys. Digest
idempotency depends on this.

If a claimed job has no registered handler, the dispatcher records a terminal
`failed` outcome for that claim even when the caller allows retries. No handler
runs and no automatic retry is scheduled: an operator must inspect the job type
and worker configuration before deciding on a new run. Claim loss and outcome
write uncertainty remain explicit errors, not proof of a committed failure.
This does not reject enqueue requests or prevent later cron occurrences.

## Cron expressions

`app/tasks/cron.py` validates expressions with `croniter` and computes the
next occurrence **in the task's own timezone**, returning UTC. `0 9 * * *`
in `Europe/Moscow` therefore means 06:00 UTC.

## Adding a task

Use the [task editor](../product/TASK_AUTOMATION.md#target-storage) or
[member CLI](../platform/CLI.md#canonical-work-tasks-worktasks). Choose
the workspace and member first. Save a title, then publish a plan when
the task needs automation. Source collection can run without a scenario.
Analysis needs a reviewed method. Scheduling and a manual run are separate
commands. Check the plan revision and card version before changing the
schedule. Deletion requires a preview and confirmation.

For a historical link, resolve the namespace and issued ID before using
a member command. An old schedule name or ID cannot serve as authorization.
The operator can inspect [schedule history](../platform/CLI.md#list-tasks)
and retained job results. The [JSON envelope](../platform/CLI.md#task-command-output-and-exit-codes)
distinguishes an unresolved target from a missing operator.

Historical runs keep selection, date windows and target parameters in their
admitted payload. The worker resolves dates in job, task, then source order.
Direct collection can refresh provider data without bypassing analysis receipts.

## Default tasks

[Bootstrap](../../app/tasks/bootstrap.py) defines the system schedules in
`DEFAULT_TASKS`. For each active workspace it checks existing aliases and
maintenance cursors before adding missing rows to `maintenance_schedules`.
Conflicting identities stop bootstrap. Existing schedules keep their state.
The source defaults in `RETIRED_SOURCE_DEFAULTS` are for inspection only.
A user must explicitly configure source work.

### Job history and one-time runs

`/app/jobs` is available to workspace admins and owners. It shows active and
failed work plus completed runs needing attention by default, with a separate
history view for completed runs without attention markers and an all-jobs view.
Ordinary terminal Jobs are removed automatically after 24 hours based on
`finished_at`; no `daily-prune` schedule or runtime process is required for this
retention. The Job row alone is deleted: one-time `@once` AgentTask cards and
analysis, receipts, and billing evidence remain. Unconfirmed or review-required
outcomes are kept for manual investigation.

The web task form's **Run now** action admits a Job and launches it in the web
process; it does not require `app.runtime`. A one-time AgentTask card is useful
when its settings should remain reusable and visible. Direct service one-offs
can use the existing job admission/enqueue and dispatcher APIs without creating
a cron task. Future scheduled runs still require `app.runtime`.

Admins can add a `prune` task in the Jobs page to set success and failure
retention periods (1–8760 hours). This policy is applied by built-in retention
even when its own schedule does not fire. The most recently updated valid active
policy wins; with no active policy, the 24-hour defaults apply. Existing prune
tasks continue to manage raw content and analysis retention; their legacy
schedule does not define Job-history retention.

Repeating a safe failed source run creates a new Job and preserves the original
row. Its source and selection snapshot is used so later edits to the recurring
task do not broaden the replay. Older runs without a reliable snapshot and runs
with external-action settings cannot be replayed from Jobs; start a new run from
the task after reviewing its current settings.

> **Tenancy note:** agent_tasks and jobs are tenant-owned (`TenantScopedMixin`).
> For each active tenant, `tick()` polls task triggers and maintenance
> cursors inside `tenant_scope(tenant.id)`. A failure in one pass does
> not prevent the other pass or the next workspace from running.
> `claim_next()` runs cross-tenant (`bypass`) to pick up any workspace's job,
> but the handler body runs scoped to `job.tenant_id`. See
> [TENANCY.md](../platform/TENANCY.md).

## Tuning

`SCHEDULER_ENABLED`, `SCHEDULER_POLL_SECONDS`, `SCHEDULER_TIMEZONE`,
`JOB_MAX_ATTEMPTS`, `JOB_RETRY_BACKOFF_SECONDS` (see `app/core/config.py`).
`prune` tasks also apply `DATA_RETENTION_MONTHS` (default 1) to analysis results
and unanalysed raw content; see `docs/platform/CONFIGURATION.md#data-retention`. Job
history uses the independent built-in policy described above.

`SCHEDULER_TIMEZONE` is only the **fallback**: a workspace's own
`tenants.timezone` decides when its tasks fire (`app/tasks/cron.py::resolve_tz`
is the single place that resolves it, used by every writer — the web form, the
admin, the CLI, the agent tool, the bootstrap and the runner). The two must
agree, because a schedule is written once at creation and re-advanced after
every fire.

Capacity, correlation identifiers and SLO selection stay with the accepted
[capacity and telemetry specification](../platform/CAPACITY_TELEMETRY_SPEC.md): the health
banners above are warning thresholds, not measured objectives.

## Why not Celery

One VPS, one operator: Redis and a Celery worker add two moving parts for a
workload measured in jobs per hour. A database queue gives atomic claiming,
retries, and an inspectable history with no extra service. It does **not** give
distributed workers across machines or priority queues — if that is ever
needed, revisit this decision. `app/celery/` is superseded and not started by
any entrypoint.

---

**Task plan contract:** For the explicit task-plan contract and versioned payload
schema, see [Agent Task Plans](AGENT_TASKS_PLAN.md).
