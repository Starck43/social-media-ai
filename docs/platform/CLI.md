# CLI Reference

> **Canonical task storage (P22-T101):** Legacy `AgentTask` / `agent_tasks` / `agent_task_sources` references below are retiring under [TASK_AUTOMATION](../product/TASK_AUTOMATION.md#target-storage). Build new features only on canonical `tasks`, `task_plan_revisions`, `task_bindings`, `task_triggers`, `task_runs`, `maintenance_schedules`, and `digest_subscriptions`.

AI Assistant's privileged operator/developer CLI, built with Typer.

```bash
python -m cli.main <command> <subcommand> [options]
```

The CLI is **operator-only**: it is not an end-user/customer client or a
token-authenticated HTTP adapter. Some entrypoints use
`tenant_scope(bypass=True)` for fleet operations; every command must still
enforce its documented identity and workspace boundary. The `task` group
requires a fresh authenticated active platform-admin context from an in-process
embedding. A standalone shell has no sign-in or impersonation option and fails
closed for this group.

Every task mutation and manual run requires an explicit
`--tenant <slug|id>`. Names and IDs resolve only inside that workspace; there
is no global fallback. `task list` remains an operator-wide read and includes a
`workspace` column. A future customer CLI must use a selected token-authenticated
HTTP/API contract, never this database-bypass path.

### Task command output and exit codes

Put `--output json` on the `task` group, before the subcommand:

```bash
python -m cli.main task --operator-user <operator-id> --output json list
python -m cli.main task --operator-user <operator-id> --output json result 42 --tenant owner
```

For a parsed task command, JSON mode writes one versioned JSON object to
standard output. It contains `schema_version`, `command`, `ok`, and
`exit_code`; successful commands also include structured `data`, while
failures include a fixed `error.code` and generic `error.message`. Credential
fields and exception/provider diagnostics are not serialized. Human output
remains the default. Typer syntax/parameter parsing errors occur before command
execution, retain Typer's diagnostic on standard error, and use exit code `2`.

| Exit code | Meaning |
|---:|---|
| `0` | Command completed |
| `1` | Command rejected or failed; JSON omits diagnostic details |
| `2` | Invalid usage or options |
| `3` | Workspace/task target not resolved |
| `4` | Trusted active platform-admin context required |

---

## Registered commands and parameters

The [generated command index](../generated/cli-commands.md) and
[parameter index](../generated/cli-options.md) are derived from the actual Typer
registration. They replace the manually duplicated top-level inventory; they do
not certify authorization or grant permission to execute commands. The policy,
workflow explanations and examples below remain handwritten.

---

## Direct Job-Type Commands

`analyze`, `prune`, `learn` and `reflect` are **direct** commands: they resolve
sources via a unified `--src` flag and run the matching job handler *now*,
without creating a task or touching the queue. They share one shape:

```bash
python -m cli.main <job_type> [options]
```

**Common options:**
| Option | Default | Description |
|---|---|---|
| `--src`, `-s` | all active | Source ids, urls or platform keyword (`vk`/`telegram`/`max`), comma/space separated |
| `--tenant` | — | Workspace slug or id (empty = all active sources) |
| `--verbose`, `-v` | `false` | Show detailed output |

**Job-type specific options:**
| Command | Extra options |
|---|---|
| `analyze` | `--scenario <id>`, `--excluded <users>`, `--keep-raw` |
| `prune` | `--days <n>` (default `7`) |
| `learn` | `--min-messages <n>` (default `8`), `--window <n>` (default `200`) |
| `reflect` | `--dedup/--no-dedup` (default on) |

**Examples:**
```bash
# Analyze sources 739 and 740 with a scenario
python -m cli.main analyze --src 739,740 --scenario 3

# Preserve staged raw content after successful analysis
python -m cli.main analyze --src 739 --scenario 3 --keep-raw

# Prune jobs older than 14 days
python -m cli.main prune --src 739 --days 14

# Learn from chat (min 5 new turns)
python -m cli.main learn --src 739 --min-messages 5
```

---

## Collect

Run manual content collection & AI analysis. Reuses the same
`ContentCollector.collect_from_source` pipeline the runtime jobs use, so the
analyzer behavior you test here is exactly what the cron/agent path runs.

```bash
python -m cli.main collect [options]
```

**Options:**
| Option | Default | Description |
|---|---|---|
| `--src`, `-s` | all active | Source ids, urls or platform keyword (`vk`/`telegram`/`max`), comma/space separated |
| `--tenant` | — | Workspace slug or id |
| `--tracked` | — | Tracked authors (`platform:external_id`): analysis keeps only items they wrote |
| `--keywords` | — | Text scope: phrases an item must contain to be analysed (inflection-aware) |
| `--start-date` | — | Lower bound `DD-MM-YYYY`; enforced client-side (VK ignores `wall.get` dates) |
| `--end-date` | — | Upper bound `DD-MM-YYYY` |
| `--force-refresh` | `false` | Re-fetch the full date range from the API (default: only what is new since the last check) |
| `--dry-on` | `false` | Rehearsal: fetch and print a bounded preview; no raw rows, no model, cursor unchanged |
| `--verbose`, `-v` | `false` | Show detailed collection output |

**Examples:**
```bash
# Collect & analyze a single source with details
python -m cli.main collect --src 739 --verbose

# Collect from several sources by id
python -m cli.main collect --src 739,740 --verbose

# Collect all active sources on VK
python -m cli.main collect --src vk --verbose

# Collect by source url, keeping only tracked authors and matching phrases
python -m cli.main collect --src https://vk.com/russkikh_natalia --tracked vk:123456 --keywords "Киров"

# Rehearse a window: see the items and relevance without writing anything or
# calling a model
python -m cli.main collect --src 3160 --start-date 01-10-2026 --dry-on --verbose

# Re-fetch the full date range from the API (analysis still deduped, so tokens
# are only spent on genuinely new/changed content)
python -m cli.main collect --src 739 --force-refresh --start-date 01-05-2025
```

> `collect --force-refresh` re-fetches via the API only. Durable analysis
> receipts remain in force, so already-covered content in the same analysis
> context is not re-analyzed. Web task force controls are removed and legacy
> stored force flags are ignored. CLI collection flags grant no web or API
> deduplication bypass.

---

## Task

Use `worktasks` as a workspace member to manage tasks. The operator
`task` group keeps historical reads, previews and confirmed report delivery.
See the [P22 interface contract](../product/UNIVERSAL_TASKS.md#shared-interfaces).

### Canonical work tasks (`worktasks`)

`worktasks` is the operator transport for the canonical task (P22-T07). It calls
the same agent-toolset handlers as the assistant, which call the same services as
`/api/v2/tasks` — there is no CLI-only rule about rights, versions or admission.
Every command needs an explicit workspace and an active member, and runs as that
member; the CLI never acts as a bypass here.

```bash
python -m cli.main worktasks --tenant owner --user 3 list --limit 20
python -m cli.main worktasks --tenant owner --user 3 show 42
python -m cli.main worktasks --tenant owner --user 3 create -t "Позвонить поставщику" --visibility workspace
python -m cli.main worktasks --tenant owner --user 3 edit 42 --version 2 --title "Позвонить в 15:00" --assignee-id 3 --due-date 2026-12-15
python -m cli.main worktasks --tenant owner --user 3 plan 42
python -m cli.main worktasks --tenant owner --user 3 preview 42 --plan plan.json
python -m cli.main worktasks --tenant owner --user 3 publish 42 --version 2 --plan plan.json
python -m cli.main worktasks --tenant owner --user 3 results 17
python -m cli.main worktasks --tenant owner --user 3 task-results 42 --limit 20 --posts
python -m cli.main worktasks --tenant owner --user 3 run 42 --expected-revision 3 --request-key call-1
python -m cli.main worktasks --tenant owner --user 3 runs 42
python -m cli.main worktasks --tenant owner --user 3 cancel-run 42 17
python -m cli.main worktasks --tenant owner --user 3 pause 42 --version 3 --comment "Ждём ответ"
python -m cli.main worktasks --tenant owner --user 3 actions 42
python -m cli.main worktasks --tenant owner --user 3 delete 42 --scope series        # preview + token
python -m cli.main worktasks --tenant owner --user 3 delete 42 --scope series --confirm <token>
python -m cli.main worktasks --tenant owner --user 3 delete-results 42 --kind analysis --item-id 99
python -m cli.main worktasks --tenant owner --user 3 decide 42 --reference local:7 --outcome accepted --preview
python -m cli.main worktasks --tenant owner --user 3 resolve planner 118
```

`worktasks run` accepts the plan revision from publication or plan inspection
as `--expected-revision`. Without it the command uses the latest published plan.
Retry with the same revision, actor and request key to read the original receipt
even after another publication. A new request for an outdated revision fails.

`worktasks edit` accepts all `UpdateTask` and `TaskReschedule` fields (`--title`, `--description`,
`--priority`, `--status`, `--visibility`, `--category`, `--tags`, `--assignee-id`, `--contact-id`,
`--parent-id`, `--due-date`, `--due-at`, `--timezone`, `--recurrence`). `worktasks task-results`
reads bounded conclusions, `post_evidence`, `collected_posts`, and digests ([P22-T65 audit](../audit/p22/p22-t65.md)).

Refusals print the same bounded `{"error", "code"}` shape as the tools and exit
non-zero, so a script can tell "denied", "stale" and "not found" apart.


### List Tasks

```bash
python -m cli.main task [--operator-user <id>] list
```

`cli task` enforces `_require_operator_context()` fail-closed; `--operator-user <id>`
binds an explicit active `is_platform_admin` user for shell invocations without relaxing
operator authorization.

An explicit invalid operator ID exits with code 4 even if the host already
has an operator. The list shows historical schedules across workspaces in
schedule ID order. The columns are `id`, `workspace`, `name`, `cron`, `job`,
`active`, `next_run_at` and `last_status`. Use `worktasks list` for member
tasks. An empty operator list says nothing about member tasks.

### Retired schedule commands

Old `task add`, `remove`, `update`, `pause` and job-type launches are
refused. A name can supply a resolution hint in the selected workspace.
It never authorizes an edit or a run. Resolve the historical schedule ID
first and stop if the reference is unavailable.

```bash
python -m cli.main worktasks --tenant owner --user 3 resolve agent 524
```

Use the returned task ID to inspect the card and plan. Scheduling uses
the current card version and published plan revision. For example, if the
resolved task is 42 and its reviewed version and revision are 5 and 3,
the following command pauses its schedule.

```bash
python -m cli.main worktasks --tenant owner --user 3 schedule 42 --off --version 5 --revision 3
```

Manual runs are separate. Deleting a task requires a fresh preview and
its confirmation token. Never replay an old launch automatically.

## Collection lanes

Preview changes to search lanes on a historical schedule. Both collection
commands are read-only. Old invocations with `--apply` exit with code 3
before opening an import file, looking up a workspace or contacting VK.
Resolve the historical ID as a workspace member with
`cli worktasks --tenant <workspace> --user <member> resolve agent <schedule_id>`.
Stop if unresolved. Review the current plan and source access in the task
editor. Never use the schedule ID as a task ID.

```bash
python -m cli.main collection lanes <task_id> [options]
```

**Options:**

| Option | Default | Description |
|---|---|---|
| `--query` | — | Search phrase of one lane (repeatable); at least one is required |
| `--content-types` | `posts` | Comma separated content types (`posts`, `comments`) |
| `--limit` | `1000` | Collection limit of the task |
| `--city` | — | City of the collection (`--city-mode` says how strict it is) |
| `--city-mode` | `prefer` | City mode: `prefer`, `require`, `review` |
| `--date-from` / `--date-to` | — | Collection window (`YYYY-MM-DD`) |
| `--retire-source` | — | Preview retirement of a linked workspace search source (repeatable) |
| `--platform` | inferred | Platform of the lanes; inferred from the task's sources when they agree |
| `--tenant` | — | Workspace slug or id; must match the task's workspace |

The command prints the lanes it would
create (`external_id`, name, phrase), the resulting `collection` block, the
sources it would retire and the sources that stay linked.

A lane owned by another task cannot be selected for retirement.

```bash
# Preview search lanes and a proposed retirement
python -m cli.main collection lanes 2027 --tenant owner \
  --query "Древиз" --query "Вревиз" --query "Кабанов" --query "Италия поездка" \
  --content-types posts,comments --limit 1000 --city "Киров" --city-mode prefer \
  --date-from 2026-10-01 --retire-source 3174
```

### Import Communities and People

Preview the VK communities and people in a pasted list. The preview
uses VK identity lookups (`groups.getById`, `users.get`). It does not
collect content, create sources or change links.

```bash
python -m cli.main collection import <task_id> [options]
```

**Options:**

| Option | Default | Description |
|---|---|---|
| `--community` | — | One community: a vk.com URL, `club113`/`public113`/`event123` id, negative id (`-113`) or screen name (repeatable) |
| `--person` | — | One person: a vk.com URL, `id12345` or positive id (repeatable) |
| `--file` | — | Path with entries, one per line; `#` comments and blank lines are ignored |
| `--tenant` | — | Workspace slug or id; must match the task's workspace |

Accepted entry forms: `https://vk.com/club113075242`, `vk.com/dreviz2000`
(with or without scheme, with query/fragment), `club113075242`,
`public113075242`, `event123`, `id12345`, a negative id (`-113075242` is a
community) and a bare screen name. A `club`/`public`/`event` prefix implies a
community, `id` implies a person; a plain screen name resolves as a community
first, then as a person. A negative id is always a community — forcing
`--person` on one is refused.

The preview shows the resolved identity and the proposed action for
each entry. It distinguishes a reusable source from one owned by a
different task. Unresolved entries are marked as skipped. Authorization
and provider failures stop the preview.

```bash
# See what would happen, without touching anything
python -m cli.main collection import 2027 --tenant owner \
  --community "https://vk.com/dreviz2000" --community public113075242 \
  --person id19149862

# Preview entries from a file
python -m cli.main collection import 2027 --tenant owner --file lanes.txt
```

---

## Digest

Build and publish digests manually.

### Send Digest Now

```bash
python -m cli.main digest send-now <period>
```

**Arguments:**
| Arg | Description |
|---|---|
| `period` | `day` or `week` |

**Examples:**
```bash
# Send today's digest
python -m cli.main digest send-now day

# Send weekly digest
python -m cli.main digest send-now week
```

Manual runs are **not idempotent** — useful for testing channel setup without
waiting for a task.

An unscoped operator run selects `DEFAULT_TENANT_SLUG` (bootstrap), and the
complete build runs with tenant bypass disabled. For another workspace use an
explicitly scoped task/direct run. Env recipients alone do not authorize sends:
they must match an active, digest-enabled binding of bootstrap. Other workspaces
use only their own active bindings. See [delivery setup](../business/DIGEST.md#configuration).

### Run Digest Direct

Same as `send-now`, but resolves sources via the unified `--src` flag:
Without `--tenant`, publication still uses bootstrap scope, not an all-client
digest. With `--tenant`, aggregation and delivery are restricted to that active
workspace; a source filter cannot widen the selected workspace.

```bash
python -m cli.main digest run [options]
```

**Options:**
| Option | Default | Description |
|---|---|---|
| `--src`, `-s` | all active | Source ids, urls or platform keyword |
| `--tenant` | — | Workspace slug or id |
| `--period` | `day` | `day` or `week` |
| `--verbose`, `-v` | `false` | Show detailed output |

```bash
python -m cli.main digest run --src 739 --period week
```

---

## Credentials

Manage platform credentials in the per-tenant Fernet-encrypted vault.

### List Credentials

```bash
python -m cli.main credentials list [--tenant <slug_or_id>]
```

Lists all vault credentials. Secrets are **never printed**. Shows `id`, tenant,
platform, kind, label, expiry, and active status.

**Options:**
| Option | Default | Description |
|---|---|---|
| `--tenant` | all | Workspace slug or id (omit for all) |

### Set Credential

```bash
python -m cli.main credentials set <platform> <kind> [options]
```

Stores (or replaces) a credential. The value is encrypted before saving.

**Arguments:**
| Arg | Description |
|---|---|
| `platform` | `vk`, `telegram`, or `max` |
| `kind` | Platform-specific kind (see table below) |

**Options:**
| Option | Default | Description |
|---|---|---|
| `--tenant` | `owner` | Workspace slug or id |
| `--label`, `-l` | `""` | Free-form note |
| `--secret`, `-s` | prompted | Secret value; hidden prompt when omitted |

**Platform/Kind combinations:**

| Platform | Valid Kinds |
|---|---|
| `vk` | `user_token`, `service_token` |
| `telegram` | `bot_token`, `api_id`, `api_hash`, `session` |
| `max` | `bot_token` |

**Examples:**
```bash
# Set VK user token (prompts for secret)
python -m cli.main credentials set vk user_token --tenant owner

# Set VK service token with label
python -m cli.main credentials set vk service_token -l "production" -s "vk_secret_123"

# Set MAX bot token
python -m cli.main credentials set max bot_token -s "max_token_456"
```

### Disable Credential

```bash
python -m cli.main credentials disable <platform> <kind> [--tenant <slug_or_id>]
```

Deactivates the newest matching credential without deleting it.

### Test Credentials

```bash
python -m cli.main credentials test [--tenant <slug_or_id>]
```

Shows where service/bot secrets come from (`vault` | `env` | `missing`) and
pings those platforms only when explicitly invoked. It does not load or check
legacy MTProto sessions. New personal Telegram authorization metadata is exposed
by the permission-scoped connector-account API/UI, not this legacy diagnostic.

### Telegram login compatibility

`credentials login telegram` now exits with a migration hint BEFORE database,
provider, prompt or secret writes. Use `/app/settings/telegram-accounts/workspace/login`
or `POST /api/v1/connector-accounts/telegram/login` with an active Bearer JWT and
workspace selection. Code/2FA submissions and explicit same-subject recovery are
bounded steps; uncertain outcomes require status lookup, never automatic replay.
Then explicitly grant each workspace, select the account/revision for sources and
enqueue new jobs. Runtime stays OFF pending validation and rollout approval.

---

## Roles

Manage roles and permissions (RBAC).

### List Roles

```bash
python -m cli.main roles list
```

Displays all roles with their permissions in a table.

### Show Role

```bash
python -m cli.main roles show <role_id>
```

Shows detailed information about a specific role: name, code, description,
and full permission list.

### Assign Default Permissions

```bash
python -m cli.main roles preset
```

Assigns default permissions to all roles based on hierarchy.

### Update Role Permissions

```bash
python -m cli.main roles update <role> <pattern...> [options]
```

Updates permissions for a role using patterns and specified strategy.

**Arguments:**
| Arg | Description |
|---|---|
| `role` | Role name (case-insensitive) |
| `pattern...` | Permission patterns with wildcards and exclusions |

**Pattern Examples:**
| Pattern | Meaning |
|---|---|
| `social.post.view` | Specific permission |
| `posts.*` | All permissions for posts |
| `*.view` | All view permissions |
| `!posts.delete` | Exclude delete permission |
| `posts.* !posts.delete` | All post permissions except delete |

**Options:**
| Option | Default | Description |
|---|---|---|
| `--strategy`, `-s` | `replace` | `replace` \| `merge` \| `synchronize` \| `update_actions` |
| `--dry-run` | `false` | Show what would be changed without making changes |

**Examples:**
```bash
# Replace all permissions for moderator role
python -m cli.main roles update moderator posts.* comments.*

# Merge: add new permissions to existing
python -m cli.main roles update moderator analytics.view -s merge

# Dry run to preview changes
python -m cli.main roles update moderator posts.* !posts.delete -s replace --dry-run
```

---

## Scenarios

Manage bot scenarios (analysis templates for sources).

### List Scenarios

```bash
python -m cli.main scenarios list [--tenant <slug_or_id>]
```

Displays all scenarios for a workspace in a table: `id`, `name`, `is_default`, `is_active`, `analysis_types`, `content_types`.

### Seed Default Scenario

```bash
python -m cli.main scenarios seed-default [--tenant <slug_or_id>] [--force]
```

Creates a default "Базовый мониторинг" scenario for the workspace if none exists.
The scenario includes sentiment + keywords analysis and uses the workspace's
default LLM model.

Use `--force` to replace an existing default scenario.

**Example:**
```bash
# Seed default scenario for the owner workspace
python -m cli.main scenarios seed-default --tenant owner

# Replace existing default
python -m cli.main scenarios seed-default --tenant owner --force
```

### Set Output Schema

```bash
python -m cli.main scenarios output-schema <scenario_id> [options]
```

Writes an explicit `output_schema` for a scenario. A scenario without one gets
its contract derived from `analysis_types` + `scope` at run time, so the fields
its prompt asks for are never validated. This command extends the derived
contract with the named fields — the derived properties and their requirements
stay untouched — and stores it per row through the guarded write path.

**Options:**

| Option | Default | Description |
|---|---|---|
| `--add-field` | — | Extra output field as `name:type` (repeatable); types: `string`, `number`, `integer`, `boolean`, `array`, `object`, `null` |
| `--require` | — | Field name to add to `required` (repeatable); a name that is not a property is skipped with a warning |
| `--base-prompt-file` | — | UTF-8 file with a new `base_prompt`, stored in the same reviewed operation |
| `--tenant` | `owner` | Workspace slug or id |
| `--apply` | off | Write the schema. Without it the command only prints the schema and the diff |

A field that already exists in the contract is not overwritten: the existing
definition is kept and reported as a warning. The candidate schema is checked
against the scenario contract before it can reach the database.

**Example:**
```bash
# Show what would be stored for scenario 1695 (dry run)
python -m cli.main scenarios output-schema 1695 --tenant owner \
  --add-field is_relevant:boolean --add-field author_role:string \
  --add-field author_city:string --add-field is_interior_designer:boolean \
  --add-field participants:array --add-field cities:array --add-field dates:array \
  --add-field quote:string --add-field url:string --require is_relevant

# Store it together with a reviewed prompt
python -m cli.main scenarios output-schema 1695 --tenant owner \
  --add-field is_relevant:boolean --add-field author_role:string \
  --base-prompt-file ./prompt-1695.txt --require is_relevant --apply
```

### Member-Scoped Scenario CRUD (RBAC-enforced)

Added in [P22-T65](../audit/p22/p22-t65.md): these commands route through `run_as_workspace_member(..., required_permission=...)`
against `analysis.scenario.*` permissions (requiring both `--tenant` and `--user`) and fail closed on missing rights or unknown tenants:

```bash
python -m cli.main scenarios show 10 --tenant owner --user 2
python -m cli.main scenarios templates --tenant owner --user 2
python -m cli.main scenarios create --tenant owner --user 2 --name "Мониторинг отзывов" --template-key monitoring
python -m cli.main scenarios update 10 --tenant owner --user 2 --description "Обновлённое описание"
python -m cli.main scenarios clone 10 --tenant owner --user 2 --name "Копия сценария"
python -m cli.main scenarios delete 10 --tenant owner --user 2
python -m cli.main scenarios suggest-prompt "Отслеживать жалобы на доставку" --tenant owner --user 2
python -m cli.main scenarios validate-prompt "Проанализируй посты: {posts}" --tenant owner --user 2
```

---

## Sources

Manage workspace content sources with strict member-scoped RBAC (`collection.source.*` via `run_as_workspace_member`).
Both `--tenant` and `--user` are required on the `sources` group ([P22-T65 audit](../audit/p22/p22-t65.md)):

```bash
python -m cli.main sources --tenant owner --user 2 list --limit 20
python -m cli.main sources --tenant owner --user 2 search -q "Киров" --platform vk --kind group
python -m cli.main sources --tenant owner --user 2 add --platform vk --source-type group --external-id 123456 --name "Сообщество"
python -m cli.main sources --tenant owner --user 2 enable 42
python -m cli.main sources --tenant owner --user 2 disable 42
```

To remove a source and its analytics permanently, first verify its workspace and ID with
`list --all`. Run
`python -m cli.main sources --tenant "$TENANT" --user "$USER_ID" delete "$SOURCE_ID"`.
The non-mutating response has exit 1 and either a hold reason, or
`confirmation_required`, an impact summary and a signed `confirmation` value.
Review the counts. Only if they match the intended action, repeat **the same
command** with `--confirm --review "$CONFIRMATION"` within ten minutes.
Do not log the review. A missing, changed or stale review does not delete anything.
This requires current workspace membership, `collection.source.view` and `collection.source.delete`. The [source removal rules](API.md#delete-source)
also apply to the CLI. Use `disable` to keep the data and stop collection.

---

## LLM catalog and local model tests

The CLI has no standalone sign-in flow. `llm provider-list`, `llm model-list`
and `llm model-test --mock` operate only inside the personal catalog of an
already-authenticated, active actor supplied by the existing permission
context. The commands use the personal-catalog service and owner-scoped model
manager queries.

Tenant bypass, workspace ownership, an admin role, an environment/default
value, an ID flag or the first catalog row never selects the catalog owner.
There is no impersonation flag or user/owner option; the embedding surface
owns establishing permission scope. In an ordinary terminal these commands
fail closed with exit 1 and a fixed redacted message without reading a catalog.

`llm provider-list` displays provider ID, name, API format, base URL, active
flag and model count for the actor's catalog. Defaults belong to models;
providers have no default flag after migration 0091. Model lifecycle commands
continue using the existing model manager; this package does not change
capability filtering or API/tool schemas. `model-list --type` remains an exact
stored-value filter.

A standalone shell invocation cannot supply that actor. Each
`python -m cli.main …` call starts a fresh process with an empty permission
context, so it cannot inherit `contextvars` from a caller:

```bash
# Standalone process, no inherited actor: exits 1 by design.
python -m cli.main llm provider-list
```

An authenticated embedding can invoke the handlers in-process inside its
established permission scope. The handler then reads only that actor's catalog:

```python
from cli.commands.llm import model_list, model_test, provider_list

provider_list()
model_list(provider=None, active=None, model_type=None)
model_test(model_id=7, prompt="Local check", mock=True)
```

`model-test --mock` in that in-process call performs an actor-scoped catalog
lookup with no provider request or key decryption. Running the same command
from a shell never authenticates anything.

`model-test` accepts a positive PostgreSQL INTEGER ID (1–2147483647) and a
nonblank prompt of at most 8000 characters. The mock lookup is restricted to
the actor's own model and provider; a foreign, missing or providerless row
fails generically. `--mock` explicitly selects the shared
`model_probe.probe_mock` service. It reads the model/provider from the
catalog but never constructs a provider client, decrypts a key, reserves
billing, journals a provider attempt or sends a request. Inactive models and
providers can be mocked: success is **not** a readiness, authorization or
provider-reachability verdict. The prompt is not echoed in the report.

Mock success prints one JSON report with `ok`, `mode`, `is_real_response`,
`content`, `tokens_spent`, `simulated_usage` and `estimated_cost_usd`. Simulated
usage and tariff estimates are not observed usage or charges; `tokens_spent`
is zero because nothing was dispatched. The shared pricing helper's zero
estimate does not establish a known-free provider tariff. Rich markup is
literal and control characters are JSON-escaped.

Without `--mock`, the command exits **1 before any catalog access or dispatch**.
The trusted CLI tenant bypass does not establish an authenticated payer. Use
the authenticated admin model-test surface for an explicitly authorized paid
probe; its current admission, permission, CSRF, capping and accounting rules
remain unchanged. No automatic fallback or CLI impersonation flag is added.
Do not grant global catalog tools to workspace chat as a workaround.

Exit codes: **0** for a successful mock; **1** for semantic validation, no
authenticated catalog actor, foreign/missing model or provider, failed or
malformed probe, catalog/lookup/service error, or the blocked real path; **2**
for Typer parsing errors. Failed catalog reads and probes print fixed generic
messages, never raw exceptions, prompts, keys, DSNs, tracebacks or provider
diagnostics. No retries.

### LLM CLI validation handoff

The remote results below are historical evidence for the earlier CLI baseline
at dev `be07e515c4fa86e856af04faf2233c0680a57acd`; they predate personal
catalog scoping and do not validate this candidate. At that revision, remote
execution used Python 3.13.14 in a separate sandbox venv, Typer 0.27.3
and Rich 15.0.0 from `requirements.txt`; Black 26.10.1 and isort 9.0.2 were
also pinned there. Direct unittest commands, without pytest/conftest:

```bash
python tests/test_llm_cli_contracts.py -v
python tests/test_llm_cli_parser.py -v
python -m isort --check-only cli/commands/llm.py tests/test_llm_cli_contracts.py tests/test_llm_cli_parser.py
python -m black --check cli/commands/llm.py tests/test_llm_cli_contracts.py tests/test_llm_cli_parser.py
git diff --check
```

Historical results: 17 whole-source handler/shared-mock tests and 8 real Typer/Rich parser
checks passed (exit 0, no skips/expected failures). On a separate clean archive
of the same dev SHA, the new tests fail as expected: handler suite 17 tests,
5 failures/5 errors; parser suite 8 tests, 5 failures (both exit 1). All model
queries, tenant context and provider boundaries were explicit doubles; no app,
settings, real DB, secrets or providers were loaded. Actual shared mock source
ran with an isolated pricing double; this is not full pricing acceptance.

Current candidate acceptance remains pending. Review the exact integrated SHA
and validate authenticated actor enforcement, existing-catalog ORM behavior,
foreign/missing/providerless rows, mock zero writes/dispatch/key access, and
exit codes in the approved local environment. The examples above are
acceptance guidance, not execution evidence or permission to start a runtime
or use a real DB. No schema, paid probe or deployment is required.

P10-T11 retains its pinned historical audit evidence in
`docs/audit/2026-10-18-cli-api-chat.md`; its probes must be reconciled against
current source. P10-T12 owns chat task-tool fixes; no task-tool/API/billing
files are changed here.

---

## Architecture Notes

### How CLI Commands Run

CLI entrypoints use `_run_platform()`, command-local `_run()`/`_platform()`
wrappers or the direct-job runner; they are not all calls to one wrapper. The
trusted operator lane starts with `tenant_scope(bypass=True)` and selected
operations re-enter a concrete workspace scope. This means:

1. Unscoped developer operations can access data across workspaces.
2. Workspace-specific commands resolve a tenant and retain their service,
   validation and accounting boundaries; bypass is not end-user authorization.
3. The `--tenant` option is used to scope operations to a specific workspace
   when needed.
4. The personal LLM catalog commands also require an authenticated actor from
   the permission context; tenant bypass never supplies a catalog owner.

### Async Execution

CLI commands that interact with the database run async code via:

```python
def _run(coro):
    from app.core.tenant_context import tenant_scope
    with tenant_scope(bypass=True):
        return asyncio.run(coro)
```

### Rich Output

The CLI uses the `rich` library for formatted tables and colored output.
Most commands are operator-facing tables/messages. `llm model-test --mock`
prints the explicit JSON report described above, with Rich markup disabled.


### Digest grouping values

Digest command help lists `themes`, `sources`, `entities`, `intent` and
`topic_chains`. `days` is web-only chronology; use `time_breakdown` for digest
chronology. Sentiment and media are metrics/cross-filters, not grouping axes.
Saved legacy task payloads with `sentiment` or `content_type` normalize to themes.

## Universal social task parity (P8-T29)

The operator can inspect a [shared task plan](../agent/AGENT_TASKS_PLAN.md#explicit-task-plans)
with `task plan`. Workspace selection adds an entitlement preview.
Use member commands for publication and execution.

### Composed research plans (P8-T40)

`task plan` accepts the shared
[version-2 definition](../agent/AGENT_TASKS_PLAN.md#composed-research-and-digest-plans-p8-t40)
for analysis with independent collection and report windows. Use
`task result` for retained stage outcomes. Generating a report is separate
from delivering it.

`task digest-send <task-id> --job-id <run-id> --tenant <workspace> --confirm`
sends the frozen report using the shared digest part receipts. Omitted
`--confirm` refuses the command. This operator command also requires the current
operator's active workspace membership and report delivery/read rights; platform
operator status alone does not grant a recipient or another workspace's data.
Uncertain parts require inspection; a repeated command does not resend sent parts.
