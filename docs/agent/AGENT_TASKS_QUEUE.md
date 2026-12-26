# Agent Tasks and Job Queue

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

- `tasks` owns the workspace card. `task_plan_revisions` pins the execution
  plan and `task_bindings` records the resources selected for that revision.
- `task_triggers` owns the next due instant. `maintenance_schedules` owns
  system work independently of user cards.
- `task_runs` stores the principal, payer, immutable input and result.
  `jobs.task_run_id` connects an attempt to its run. A queue claim records
  the worker attempt and its lease.

### Source-aware run admission

Manual launches and trigger ticks share [run admission](../../app/services/task_run_admission.py).
The workspace lock serializes admission with source edits. A published plan
selects explicit bindings or an explicit dynamic scope. Losing a binding
cannot widen the selection. Active runs use their admitted inputs. Shared
sources remain available after task deletion and private lanes stay private.
Taskless collection and analysis use `JobManager.admit_source_job`.

<a id="clearing-the-queue-appjobs"></a>
<a id="queue-health-signals-appjobs"></a>

### Operator job queue (`JobAdmin` in SQLAdmin)

[P22-T82](../audit/p22/p22-t82.md) retired the workspace `/app/jobs` queue UI
and moved redacted job inspection and confirmed lifecycle controls to SQLAdmin
(`JobAdmin` at `/admin/job/list` and `/admin/job/operate/{operation}`; see
[ADMIN job queue ownership](../platform/ADMIN.md#job-queue-ownership-p22-t82)).

- **Workspace users** inspect run status and cancel active canonical runs
  through `/web/tasks/{id}/run-history`, `/api/v2/tasks/{id}/runs`, `worktasks`,
  and `work_task_*` tools — not raw `jobs` rows.
- **In-app confirmation** for canonical task, run and source actions uses the
  shared `web/_confirm.html` / `js/ui-confirm.js` dialog (`data-confirm`,
  `requestSubmit`, no native browser `confirm()`).
- **Queue health signals** in `JobAdmin` summarize overdue pending jobs (`run_at`
  > 15 min ago), stale running claims (`locked_at` > 30 min, matching
  `JobManager.reap_stale`), and unconfirmed failures (`app/jobs/recovery_policy.py`)
  using redacted counts and whole minutes only.

<a id="the-reaction-when-to-look-and-what-to-do"></a>

## How a run happens

1. A member launches the current revision or the scheduler claims a due
   trigger. An occurrence key prevents a competing tick from creating a
   second run.
2. Admission verifies the authorized plan and creates a run and a
   `task.execute` job. The worker rechecks access to each pinned resource.
3. Claim generation protects progress and completion. A lost worker leaves
   an uncertain outcome for investigation. A retry must preserve the
   original intent and any confirmed effects.
4. The task history reads run receipts. Queue retention cannot authorize
   redispatch or convert an uncertain result to success.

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
`DEFAULT_TASKS`. For each active workspace it verifies the storage guards and
maintenance cursors before adding missing rows to `maintenance_schedules`.
Conflicting identities stop bootstrap. Existing schedules keep their state.
The source defaults in `RETIRED_SOURCE_DEFAULTS` are for inspection only.
A user must explicitly configure source work.

### Job history and one-time runs

Operator job inspection lives in SQLAdmin (`JobAdmin` at `/admin/job/list`),
where redacted list/detail views separate active/failed/review-required work
from completed history (the former `/app/jobs` page was retired in P22-T82).
Ordinary terminal Jobs are removed automatically after 24 hours based on
`finished_at`; no `daily-prune` schedule or runtime process is required for this
retention. Run history, analysis, billing and audit evidence have their own
retention rules. Unconfirmed outcomes remain under review. Scheduled work
requires a running scheduler and worker.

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
