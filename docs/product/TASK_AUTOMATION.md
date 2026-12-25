# Creating and automating a task

Both the task hub and social collection editor create the existing canonical [Task](../../app/models/planner/canonical_task.py) in `tasks`. Saving requires a title. Scheduling and running are separate commands. Migrate callers of [AgentTask](../../app/models/scheduling/agent_task.py) to task, plan and trigger commands, then verify remaining retirement gates under [P22-T85](../tasks/p22-t85.md). A direct table rename would collide with `tasks`. Add no parallel writers or new legacy payload fields.

## Target storage

Owner decision of 2026-12-14 supersedes the earlier freeze-only endpoint. Retire AgentTask in phases. The following is the target, not a description of deployed tables. [T85](../tasks/p22-t85.md#coordinated-transition-and-rollback) owns sequencing, verification and reversal.

| Responsibility | Durable authority | Boundary |
| --- | --- | --- |
| Card and access | tasks, task_participants | One workspace-scoped identity across Web, API, CLI and agent. Saving never starts paid work. |
| Automation | task_plan_revisions, task_bindings, task_triggers | Pin revision, authorized resources, schedule, filters, actions, dry-run and limits. Recheck access on execution. No new AgentTask writes or fallback on refusal. |
| Execution | task_runs, jobs | Runs own user history. Jobs are bounded work items. Preserve active claims, replay keys, unsettled outcomes and latest required receipts across pruning. |
| Sources | social_sources, task_bindings | [T96 synthetic evidence](../audit/p22/p22-t96.md) separates use, private ownership and credential consent. Deleting a card preserves shared sources and deactivates orphan private lanes without publishing them. |
| Operations | maintenance_schedules | [T97](../audit/p22/p22-t97.md) replaces schedule aliases with scoped IDs and verified payer authority. Bound idle work and expose last check and next due in admin. |
| Delivery | digest_subscriptions, digest_subscription_batches, morning_brief_settings | [T98](../audit/p22/p22-t98.md) owns next due and delivery evidence separately from task execution. Enforce one batch per period and one signed brief per recipient and occurrence. |
| Effects and costs | action, delivery, audit and billing ledgers | [T99](../audit/p22/p22-t99.md) verifies principal, explicit consent, stable guard keys and immutable receipts across retries in isolation. T85 gates operational transfer. |
| Entry points | canonical commands and read models | [T100](../audit/p22/p22-t100.md) verifies equivalent permissions, stale-write refusal, explicit confirmation and provider-aware recovery. [T101](../tasks/p22-t101.md) removes obsolete writers and storage after verified migration. |

## Resources and execution

A task may bind several workspace-authorized resources, including mailboxes from different accounts. The catalog «Источники» groups resources by kind. Only «Источники социальных сетей» uses [SocialSource](../../app/models/collection/source.py) (`social_sources`). An authorized mailbox, folder or portal uses its own resource binding. The permission key remains `collection.source`. Derive its display label from platform, resource kind and external ID or slug. The adapter selects collection mode. Resolve credentials from the authorized connection at execution; the form needs no token-owner field.

The selected operation determines required parameters. Keep maintenance, pruning and digest delivery job types internal. The user can attach a scenario and choose an agent after saving. Read through an admitted provider API or a registered connector/gateway capability. If neither is available, show the missing capability. For mail triage, read each selected mailbox, group by sender, classify importance using the scenario, validate the structured result and store it in the chosen destination. Moving mail requires a separately authorized write operation. Scenario instructions express analysis goals, tracked authors and conditions; execution still enforces rights and approvals. A digest is an optional output step.

## Social search editor

Show platform selection only for social search. Ask once for “Что искать”, phrase matching and an optional collection period. Offer a free-text location where supported; the adapter resolves the provider identifier and reports ambiguity. Keep automatic launch time and timezone separate from the period searched.

VK searches people and communities automatically within available permissions. The credential is picked automatically from the methods the collection will call — never from the source type and never by asking the user to choose L1/L2: a plan that searches people or communities requires personal access (L2) and, when no personal connection is usable, refuses with a connect-VK prompt instead of silently running on the service credential (L1) with unavailable discovery lanes. An expired-but-refreshable personal token counts as usable: it is renewed from its refresh token at access-check and request time, so scheduled runs do not depend on the hourly access-token lifetime. Surface unavailable coverage. Search posts, reposts and post comments wherever the adapter supports them. Automatically process matches without candidate confirmation. Omit candidate caps, duplicate mention queries, object type switches, connection mode, goal, source-scope and rolling-window controls from the editor.

Define one social request page-size setting in [core configuration](../../app/core/config.py), clamped to provider maxima. Continue in background from a durable cursor until the period is exhausted or a provider, budget or permission boundary intervenes. Deduplicate on retry and report partial coverage. The setting controls each request, independently of the total result count.

## Implementation design and migration inventory

[P22-T22 card](../audit/p22/p22-t22.md) · [Universal task model](UNIVERSAL_TASKS.md) ·
[Phase P22](../phases/p22-universal-tasks.md) · [Editor prototype](prototypes/workspace.html)

**Status: approved 2026-11-29; implementation round 1 landed.** The owner approved this note and all
five recommendations below. [P22-T22](../audit/p22/p22-t22.md) records what was built, what was checked
and what is still open.

## The decision in one paragraph

A task is one canonical `Task` row. What used to be "an agent task" is now **optional automation
attached to that same task**: a set of typed parameters, one or more resource bindings and an
optional trigger, all carried by an immutable plan revision. `AgentTask` keeps running existing
scheduled collection during the rollout and receives no new writer. Personal, team and automated
work are three journeys through one editor whose fields come from the chosen sources and steps,
not from a job-type dropdown. No new universal table is introduced for sources: a source is a
catalog capability plus a kind plus an authorized selection, and each kind keeps its own sink.

## Words used in this note

Plain definitions, because the same words mean different things elsewhere in the project.

| Word | Here it means |
| --- | --- |
| **plan revision** | One saved, numbered snapshot of "what a task should read and do on a run". It is never edited: a change creates revision 2, 3, … and old runs keep pointing at the revision they used. |
| **contract** | Not a legal document and not an API token. It is the written rule set this card must obey — here: the shapes that are allowed (what a parameter may contain, which kinds may be bound) and the one function that decides whether a shape is valid. "The plan contract refuses a kind" = `ExecutionPlan` validation raises an error for it. |
| **binding** | One "this task may read from *that* exactly" link: a named slot plus the authorized account/folder/community it points at. |
| **capability** | One catalog entry saying "this provider supports this operation over this kind of resource, through this handler". It is the thing that must exist before a task can select a source. |
| **sink** | Where the collected data lands. `CollectedItem` for social posts, `UnifiedMessage` for correspondence, the file catalog for disk metadata. |
| **typed parameter** | A setting with a name, a type and a range, checked before saving — as opposed to today's free-form JSON where any key is accepted silently. |
| **publisher** | The command that saves a revision (preview → publish). It exists as a service today but no screen calls it. |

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

## Which entity owns what

| Entity | Owns | Must not become |
| --- | --- | --- |
| `Platform` (`app/models/collection/platform.py`) | Shared social identity and operator-managed non-secret transport defaults: `base_url`, `params`, `platform_type`. `PlatformType` already enumerates `EMAIL`, `BITRIX24`, `ONEC`, `YANDEX_DISK`, `MAILRU_CLOUD`, `LOCAL_GATEWAY`. | A connector registry. A new provider does not need a row; a row teaches the code nothing (T23). |
| `SocialSource` (`app/models/collection/source.py`) | One collectable social object: `platform_id` + `external_id` + `source_type` + per-platform search `params` + Telegram push watermark + task-scoped query lane. | The universal resource. Mail, disk, portal and local files are not `SocialSource` rows. |
| `WorkspaceConnection` (`app/models/integrations/connection.py`) | The universal connected account: `provider_id`, `auth_method`, `account_key`, encrypted secret, `state`, `schema_version`. | A holder of per-source search fields. |
| Canonical `Task` (`app/models/planner/canonical_task.py`) | Identity, ownership, participation, deadline, recurrence, visibility, priority, status, `version`. | A copy of the plan. |
| `TaskPlanRevision` + `TaskPlanBinding` (`app/models/planner/execution_plan.py`) | The versioned, validated automation: ordered steps, typed parameters, typed bindings, trigger policy, dry-run. Immutable after publication. | A second task row. |
| `TaskTrigger` / `TaskRun` (`app/models/planner/task_run.py`) | The armed schedule and the durable receipt: pinned revision, principal, payer, admitted inputs, outcome. | A place to re-derive the plan. |
| `AgentTask` (`app/models/scheduling/agent_task.py`) | Today: cron, `job_type`, untyped `payload`, trigger/action guards, source set. | The automation surface for new tasks. It is the legacy scheduler during rollout. |
| `ResourceKind` + `Capability` (`app/integrations/catalog/task_capabilities.py`) | The source plugin seam: which operations exist, for which kind, over which provider, needing which credential pin, with a handler. | A dynamic plugin loader. Registration stays explicit and server-owned. |

Rule adopted here and already matching the accepted
[connector extension spec](../connectors/CONNECTOR_JOB_EXTENSION_SPEC.md): **only
`SOCIAL_SOURCE` binds to `Source`; mail binds to a connection plus a folder path; disk binds to a
connection plus a path; a local root binds to a paired device plus a root; a portal binds to a
connection plus an object filter.** One `Binding` contract, different selections, no column moves.

## Three journeys, one identity

| Journey | What the person gives | What is written | What is *not* written |
| --- | --- | --- | --- |
| Note / obligation (personal or team) | Title, optional description, deadline, priority, assignee, visibility | One `Task` row; participants; a reminder through the planner reminder service when a deadline exists | No plan revision, no `AgentTask`, no trigger, no run, no job |
| Collection (no LLM) | Title, source selection, window, optional schedule | `Task` + one plan revision with one read step + bindings (+ trigger when scheduled) | No scenario, no analysis, no LLM charge, no `AgentTask` |
| Collection + analysis (+ digest) | The above, plus a scenario, optional targets, optional destination | The same `Task` and revision, with the analysis step pinning the scenario revision; run receipts carry payer and coverage | A separate entity, a parallel scheduler row, a second task identity |

The canonical `Task` never changes identity when automation is attached: publication bumps
`Task.version` and adds a revision under the same `task_id` (`publish`, `task_execution_plans.py:271`).
`work_task_publish` with `launch_request_key` couples that publication with manual run admission
in one transaction and one confirmed action: the gate names payment when applicable, saving and
launch; a replay returns the same revision and run, and a conflict leaves no new revision or run.
Publishing without the key still only saves the revision; scheduling remains `work_task_schedule`.

## Typed parameters

Parameters live in the plan revision, next to the steps that consume them — never in a free-form
`payload` of the task row. The revision is already versioned (`version: Literal[1]`) and validated
with `extra="forbid"`, so an unknown key is a bounded error instead of silent data loss.

### Three layers, so a value is stored once

Most of today's duplication comes from mixing three different questions into one flat payload. The
parameter model separates them, and every editor field belongs to exactly one layer:

| Layer | Question | Model | Editor fields |
| --- | --- | --- | --- |
| Selection | *What may be read?* | `Binding` (capability + authorized selection) and `source_scope` (`selected` / `all_authorized` / `discovery`) | account, folder, path, portal filter, community, scope mode |
| Intent | *How much, and which content?* | `CollectionIntent` (`app/services/collection/intent.py`), `ReadWindow` | content types, engagement, phrases, comment/candidate limits, city, window |
| Methodology | *What must be done with it?* | pinned scenario revision + its declared targets (`PAYLOAD_PARAMS`) + digest settings | scenario, targets, digest period/grouping |

A value is typed in its own layer and derived everywhere else. Two current duplicates collapse under
this rule: `payload["collection"]` repeats `payload["task_plan"]["collection"]` (same value stored
twice — the plan block owns it, the parser keeps reading the old key), and `tracked_users` is not a
source selection any more: sources are bindings, so it stays only as an *author* filter inside the
intent.

### Four origins for a field, and only one of them is the keyboard

| Origin | Example | Rule |
| --- | --- | --- |
| Typed by the person | title, deadline, assignee, mailbox folder, phrases, brand names | Ask only when the value cannot be derived. |
| Derived from the selected source and its kind | VK access mode, Telegram grant pin, mailbox + folder, disk path, paired root, portal filter | The capability's kind decides the selector; the connection decides what is authorized. Never ask for a value the selector already fixed. |
| Derived from the chosen scenario | target inputs (`brands`, `competitors`, `hashtags`, `influencer_names`, `topic_list`) | Render only the targets the pinned scenario's analysis types declare (`PAYLOAD_PARAMS`). A collection-only task asks for none. |
| Derived from the chosen operation | `max_items` and `window` exist only for `mail.read_headers`; `window`/discovery exist only for social reads; `digest` period only when a digest step exists | A field appears because a step consumes it, and is refused when a step does not (`check_graph`, `invalid_step_parameters`). |
| Workspace default (simply shown, editable) | timezone, dry-run off, window of 7 days, retention | Filled, visible in the summary, never re-asked. |

Rules that make the form short without losing universality:

1. **One value is typed once.** A phrase list belongs to the intent; the platform adapter derives
   lanes from it. A brand list belongs to the scenario's targets; the analysis step reads it.
2. **Visibility follows the graph.** Sources decide which scope fields exist; the scenario decides
   which target fields exist; the operation decides which limit fields exist.
3. **A field that cannot be honoured is refused, not hidden after submission.** Validation returns
   one bounded code for the affected step and source and keeps the draft.
4. **Removing an answer invalidates only what it justified.** Switching a source clears its
   path/grant and nothing else; clearing a scenario clears its targets, not the window.
5. **Discovery is a *selection mode*, not a field wall.** `source_scope` stays one of
   `selected` / `all_authorized` / `discovery` in the plan. The editor derives it from the resource selection and search operation.

### Field budget (target)

| Branch | Fields *typed* | Derived / prefilled |
| --- | --- | --- |
| Note | 1 (`title`), optionally 2 (`due`, `priority`) | — |
| Team task | 1 + assignee (+ visibility) | — |
| Social collection | title, platform, query, phrase matching, optional period and supported location | authorized access, search coverage and request page size |
| Social + analysis | + scenario | target inputs from the scenario (0–5), digest period only if a digest step |
| Mailbox read | title, one or more account/folder pairs, optional period, `max_items` | grouping defaults |
| Disk / portal / local root | title, account, path or filter | — |

Against 67 `Form(...)` parameters in one signature today, every one of these journeys becomes a
bounded subset with a single required field.

### Where the parameter schema lives

The typed parameter model **already exists for social** and must be generalized, not reinvented:

| Existing piece | What it already is |
| --- | --- |
| `TaskPlan` (`app/services/task_plans.py:112`) | Frozen, validated parameter set: goal, platforms, scope, source ids, collection, window, scenario, trigger, VK access, pipeline |
| `CollectionIntent` (`app/services/collection/intent.py:141`) | Versioned intent with deterministic parsing and a canonical serializer (`collection_block`) |
| `parse_task_plan` / `task_plan_block` | One parser and one serializer, already used by web, CLI, API and agent tools |
| `map_social_plan` (`app/services/execution_plan_contracts.py`) | Already converts a saved `TaskPlan` into plan steps, bindings, trigger and a round-trippable `social_plan` block |
| `resolve_task_plan_create` (`app/services/task_preparation.py`) | Pure preparation of canonical values from legacy create input, including conflict detection |

So T22 does not invent a vocabulary. It adds per-operation parameter objects beside `ExecutionPlan`
for the kinds `TaskPlan` does not cover (`_PLATFORMS = {"vk", "telegram"}`), keeps the social leg
reusing `TaskPlan`/`CollectionIntent` verbatim through `social_plan`, and validates everything with the
existing `parse_execution_plan`. No second validator, no second social plan parser.

### Selected VK collection preview

Use a canonical task ID. The agent's `work_task_preview`, CLI `worktasks preview --plan` file and v2 `POST /tasks/{task_id}/plan/preview` plan field accept a draft containing only `social_plan`. Supply selected source IDs, the checked VK access selection, an explicit window and a once or scheduled trigger. A schedule needs a timezone. The standard mapper derives a read binding per selected source. A scenario ID adds analysis after collection. The draft never opts into personal payment.

The preview returns the full `execution_plan` after the ordinary resource checks. Respect `runnable` and `unavailable_reasons`. Obtain explicit payment consent where required and preview any changed graph again. Publish the full graph with the reviewed task version. A fresh publication neither enqueues work nor arms a schedule. Enable the returned revision separately using its new task version. For an immediate agent launch pass `expected_revision` with the request key to bind the confirmation to that revision. Existing calls without a revision continue to resolve the current plan. Keep existing execution graphs for other providers and discovery.

### Legacy payload → typed parameters, without loss

The card requires reading existing unversioned payloads without dropping data. The delivery path is
one mapper, `map_social_plan`, which already refuses a mismatch (`legacy_selection_mismatch`,
`unsupported_legacy_job`) instead of guessing. Inventory of what a live row may carry:

| Payload key | Typed destination |
| --- | --- |
| `task_plan` (`version`, `platforms`, `source_scope`, `source_ids`, `collection`, `window`, `scenario_id`, `trigger`, `goal`, `vk_access`, `pipeline`, `digest`) | revision steps + bindings + trigger + `social_plan` |
| `collection` | `social_plan.collection` (collapse the duplicate on write) |
| `scenario_id` | the analysis step's `scenario_id` |
| `collect_before_analyze`, `force_reanalyze`, `cli_dates` | read step choice (`social.collect` vs `social.cached`) and the fixed window |
| `tracked_users`, `keywords_list`, `keywords_match` | intent: authors filter and phrases |
| `brands`, `competitors`, `hashtags`, `influencer_names`, `topic_list` | the pinned scenario's targets |
| `period`, `group_by`, `time_breakdown` | digest step parameters |
| `mode`, `success_hours`, `failure_hours` | retention policy of a prune job — an operator job, not a task plan |
| `kind`, `pending_setup` (social brief) | trigger/action guarded legacy row — keeps its own semantics until final parity under P22-T85 |

A row with no `task_plan` is a legacy row and keeps its own behaviour; T22 must not fabricate a plan
for it (`read_saved_task_plan` returns `None` deliberately).

### Draft state: what is stored before publication

Publication is immutable, so a half-filled automation branch must never be written as a revision, and
it must not fall back into the untyped `AgentTask.payload` either. Proposal:

- the **task** is saved title-first and exists immediately (that is the whole point of the shape);
- the **automation branch** stays a draft in the editor's request state, revalidated server-side by
the pure preparation layer (`resolve_task_plan_create`) before every render;
- **nothing** is persisted until the person confirms publication, which adds exactly one revision;
- optional client-side draft retention (`sessionStorage`, per task id) is the editor's choice and
  stores no secrets and no grants — only the same bounded values it renders.

Price of this choice, stated plainly: leaving the page mid-branch loses a draft that was never
published. The benefit is that no schema, flag or table is added, and the immutability of revisions
stays absolute. A persisted draft (a `Task.draft_encrypted` column or draft table) is a legitimate
alternative and is the second decision below.

### The legacy create route

The owner retired legacy schedule writes after client and approval inventory.
An authorized, CSRF-checked POST to `/web/tasks` or `/tasks` returns 303 to
`/web/tasks/new` with a notice. No form data is forwarded or saved. Review
the plan in the editor before scheduling or running it.

Legacy v1 creation, execution and mutations return 409 with v2 guidance.
For an existing schedule, read `/api/v2/tasks/legacy/agent/{legacy_id}`
first. Stop if resolution fails. Never substitute a schedule ID. Review
the current card version and plan revision for scheduling. Deletion requires
a fresh preview and confirmation. Do not replay an old launch as a new intent.
CLI writers use `worktasks` with an explicit workspace member. An operator
does not inherit that identity. Old links and result, preview and digest
receipt access remain subject to their existing grants. T85 owns operational
reversal and storage retirement.

## Adding a new source: five pieces

A new source is usable by a task when all five exist:

1. a `Provider` with an auth method in the catalog (`app/integrations/catalog/__init__.py`);
2. a `Capability` with a `kind`, a non-null `handler`, a declared credential pin (T23);
3. an `Operation` in `OPERATIONS` that consumes that `kind`;
4. a result sink for that kind;
5. an adapter factory registered explicitly (`CONNECTOR_JOB_EXTENSION_SPEC.md`, rule: one factory
   per selected capability, no dynamic loader).

State per source on this revision:

| Source | Connection | Capability | Kind | Resolver | Plan operation | Sink |
| --- | --- | --- | --- | --- | --- | --- |
| VK | personal token / OAuth | `vk.posts.read` | social | yes | `social.collect`, `social.cached` | `CollectedItem` |
| Telegram session | session | `telegram.session.read` | social | yes | same | `CollectedItem` |
| Telegram bot | bot token | `telegram.bot.read`, `handler=None` | social | refused | same | `CollectedItem` |
| Mail.ru / Yandex / Gmail / custom | app password | `*.headers.read` | mail folder | yes | `mail.read_headers`, `mail.group_by_sender` | `UnifiedMessage` |
| Yandex Disk / Mail.ru Cloud | OAuth / WebDAV | `*.folders.list` | disk folder | yes | `disk.list_folder` | File catalog metadata |
| Bitrix24 | OAuth / webhook | **none** | — | — | **none** | none — CRM/messaging connector, client cards planned |
| 1C | OData credentials | **none** | — | — | **none** | none |
| Local gateway | mTLS fingerprint | `local_gateway.search`, handler `connector_gateway` | paired root | yes, behind two off-by-default flags | **none** | **none** |
| Web search | no connection | — | not a `ResourceKind` | — | **none** | evidence snapshots in `WebResearchService` |

Two honest consequences. **1C** is a described provider with an auth method and no capability at
all: it is not a source a task can select, and making it one is catalog, operation and sink work,
not a schema change. **Bitrix24** stays a CRM/messaging connector: it is not a task source, and
its former read-time task projection was removed as a browsing surface, not automation. The
`PORTAL` resource kind and its resolver branch stay for a future client-card capability.

[P22-T28](../audit/p22/p22-t28.md) added disk folders to both `Binding.selection()`
and the database binding constraint. The binding holds the connection and path.
See the [disk example](#4-disk-folder) for the runtime contract.

## Worked examples

Each example states the editor steps, the typed parameters, the plan steps and the sink.

### 1. Reminder — «Написать отчёт по кварталу, до пятницы»

- Steps: title → «Срок и важность» → save. Nothing else is shown; no automation branch appears.
- Writes: `Task` (+ `task_participants` when shared, + planner reminder when a deadline is set).
- Parameters: none. Plan: none. Trigger: none. Sink: none.
- Works today: yes, through the canonical card of T08 without calling `POST /web/tasks`.

### 2. Mailbox filter — «Разобрать почту по отправителям, по понедельникам»

- Steps: title → «Добавить источники» → pick the authorized mailbox account and folder → «Когда
  запускать?» weekly → summary.
- Typed parameters (inside the revision, encrypted `definition`):

```json
{"steps":[{"name":"read","operation":"mail.read_headers","bindings":["mail"],"max_items":200,
           "window":{"type":"rolling","days":7}},
          {"name":"group","operation":"mail.group_by_sender","inputs":{"mail":["read"]}}],
 "bindings":[{"name":"mail","capability":"yandex_mail.headers.read","resource_id":12,
              "path":"INBOX","credential_pin":{"kind":"account","digest":"<64 hex pin>"}}],
 "trigger":{"type":"schedule","cron":"0 9 * * 1","timezone":"Europe/Moscow"}}
```

- Sink: `UnifiedMessage` / `MessageThread` upserts (T10), receipt per source.
- Missing today: `messages.store_groups` runtime (T10) and the publisher (T24). Binding and
  validation work; the trigger cannot be armed because no revision can be published.

### 3. Social collection with analysis — «Мониторинг VK, ежедневно»

- Steps: title → sources (2 communities) → scenario «Мониторинг VK» → phrases, brands (only the
  scenario's targets) → window 7 days → daily 09:00 → preview (sources, window, estimated use,
  no LLM charge for collection-only) → publish.
- Typed parameters: `CollectionIntent` (`content_types`, `engagement_types`, `comment_limits`,
  `candidate_limits`, `discovery` only in discovery mode) + `social_plan` (sources, window,
  scenario) + `Trigger`.
- Plan: `read_posts` (`social.collect`, social binding per source) → `analyze` (`social.analyze`,
  `scenario_id`, input `posts`) → optional `digest`.
- Sink: `CollectedItem` write-ahead, then the analysis record.
- Missing today: publisher (T24); the seven-parameter limit set stays where it is.

### 4. Disk folder

Bind the authorized connection and folder once. A `disk.list_folder` step takes
`{"max_items":50}` (1–1000) and lists immediate children. Each page rechecks
access and folder policy. The [worker](../../app/services/task_run_disk.py)
updates catalog metadata and reports counts and partial coverage. Listing
requires no scenario. A scenario cannot grant file access, open an original,
or turn a metadata observation into a versioned copy. This describes the
execution plan, without assuming a dedicated task editor for disk folders.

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

## What stays untouched

`Source` and `Platform` semantics; `CollectedItem`'s write-ahead contract; `UnifiedMessage` upserts;
`compatibility_writer` aliases; the VK and Telegram adapters; `docs/connectors/CONNECTOR_JOB_EXTENSION_SPEC.md`
(`SOCIAL_SOURCE`/`MAIL_FOLDER` remain the only kinds that bind until an operation exists for
another one); the planner reminder and recurrence services; existing `AgentTask` writers until final parity under P22-T85.

## Decision history

**Resolved 2026-11-29: all five accepted as recommended** ((1) approved, (2a) settings inside the plan
revision, (3a) no persisted draft before publication, (4a) disk folder next, (5a) freeze `AgentTask`
after P22-T85 parity, no deletion). Decision 5 was superseded on 2026-12-14 by [target storage](#target-storage). The choice text is kept so the reasoning stays readable.

Each item states the choice, both ways, and the recommendation. "Default if you say nothing" is the
proposed way, so silence never blocks the card.

1. **Approve this note?** Yes → it becomes the T22 rule set and implementation starts. No → say
   which part is wrong and we revise before any code. *Default: not approved, nothing is built.*
2. **Where the automation settings are stored.** (a) Inside the plan revision: one validated
   snapshot, one publication path, history for free. (b) In a separate `automation` block on the
   task row: easier to edit, but needs its own versioning, its own validator and a rule for what a
   run does when the settings changed mid-run. **Recommended: (a).** *Default: (a).*
3. **What happens to a half-configured task.** (a) The task is saved at once; the automation branch
   lives only in the open page until «Опубликовать», so closing the page loses an unfinished
   branch but never the task, and no new database column is needed. (b) Save an unpublished draft
   in the database, so a reload keeps it — one new column or table, one more state to migrate and
   clean up. **Recommended: (a)** for now; (b) can be added later without moving anything.
   *Default: (a).*
4. **Which missing source comes next.** (a) Disk folder: put files in, get collected documents.
   (b) Bitrix24: pull the portal's tasks into the task list. (c) 1C: the most work — it has no
   capability yet at all, so it needs catalog entry, operation and storage first. In every case
   the remaining work is the same three pieces: an operation, a place to store results, a handler.
   **Recommended: (a)**, because collection without a portal workflow is the smallest honest step
   and it proves the source plugin rule with real data. *Default: nothing is scheduled; the card
   stays out of scope.*
5. **Retire agent_tasks.** Freeze is an intermediate checkpoint. Remove the table after caller migration, isolated restoration and a separately authorized public operation.

## Scope split

T22 owns the typed parameter model, the progressive field derivation and this note. [P22-T28](../archive/tasks/p22-t28.md)
is the first new source under decision 4a: `disk.list_folder`, the `DISK_FOLDER` kind admission and the
existing file catalog as its sink. T23 owns the
generic credential pin and the fail-closed provider dispatch. T24 owns preview/publication and the
social runtime. T10 owns correspondence readers and `messages.store_groups`. T25/T26 add steps and
priority rules as plan-level data, not new task fields. T27 fills `PLAN_CATALOG` so a plan actually
gates a connector. [P22-T12](../audit/p22/p22-t12.md) covered the local cutover. P22-T85 tracks remaining legacy retirement.

## Post-T101 documentation retirement

When [P22-T101](../tasks/p22-t101.md) and [P22-T85](../tasks/p22-t85.md) finish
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
