# Agent Task Plans

The P8 plan below governs social collection and analysis. In [P22](../product/UNIVERSAL_TASKS.md), this becomes optional execution on a Task.

## Explicit task plans

Owner-approved direction (2026-10-25), tracked by the accepted [P8-T29](../audit/p8/p8-t29.md) and
the sequenced follow-ups in [P8](../phases/p8-first-value-ui.md). This is a target
contract, not evidence of completed implementation or live VK availability.
The AI chat is the primary workspace across request, clarification, preview,
execution, status, results and follow-up. Dedicated source, scenario, task,
schedule and digest pages remain first-class, directly accessible settings and
management surfaces over the same persisted state. Preserve the existing design.

## Model

| Concept | Responsibility |
| --- | --- |
| Workspace | Tasks, data, results and membership rights |
| Conversation | Requests/discussion and references to tasks/results |
| Platform | Provider ecosystem/type, such as VK or Telegram |
| Connector | Implemented adapter and its typed operations/capabilities |
| Connection | Credential/grant owner, scopes, selected account and health state |
| Gateway | Authorized execution route/environment; future local/private gateways are explicitly paired and scoped |
| Resource | General input/output object; social Sources are the first input type |
| Source | Concrete social input target or query lane |
| Scenario | Reusable analysis methodology and result requirements |
| Social task definition | Declarative goal, sources, scenario, window, trigger, limits and output |
| Execution plan | Concrete bounded operations reusing the existing runtime/jobs |
| Run | One task occurrence with effective configuration snapshot, progress, payer, cost and outcomes; may use multiple jobs |
| Result | Evidence-backed output, source identity, dates and links |
| Digest | Period report over analytics; generation and delivery are separate |

Reuse existing tasks, managers, jobs, collection lanes and analytics. The model
does not require one new SQL table per concept or another workflow engine.
Future local gateways expose explicitly granted resources, not arbitrary shell
or network access. No non-social connector is implemented in this package.

Implemented interface names: `parse_task_plan`/`map_social_plan` normalize the
versioned `social_plan` / `task_plan` inputs into canonical `ExecutionPlan` v1
revisions and `task_bindings`. `POST /api/v1/tasks/plan` previews; canonical
writes, previews, publication and manual runs live on `/api/v2/tasks` (legacy
`POST /api/v1/tasks/run/plan` and other v1 task mutations are retired with
`409 legacy_write_retired`), and `GET /api/v1/tasks/{id}/result` / `GET /api/v2/tasks/{id}/results`
read bounded permitted outcomes. Member CLI uses `worktasks` (`create`, `edit`,
`preview`, `publish`, `run`, `task-results`, `schedule`), while operator `task`
retains `task plan` and `task result` (old write commands and `--task-plan` are
retired). Chat uses `work_task_*` (`work_task_create`, `work_task_preview`,
`work_task_publish`, `work_task_run`, `work_task_get`, `work_task_read_results`)
alongside `search_plan`, `task_plan`, `task_get` and `task_result` (`task_execute_once`
was removed in P22-T101). Implementation status and exact checks remain in the task card.

### User input and surfaces

Six input groups: goal, data, processing, result, timing and limits. Chat should
carry the user through the full task lifecycle; it must not route the main work
through management forms. Source, scenario, task, schedule and digest pages stay
independently accessible for setup, review and direct editing. Web forms, API,
CLI, admin and agent tools use shared validation/services and the same persisted
definitions. Existing components and navigation remain; no redesign. The
accepted chat-first journey and standalone management evidence are in
[P8-T39](../audit/p8/p8-t39.md).

- **Sources:** platform, external identity, connection/mode, collection settings,
  health and related tasks. Label temporary task-owned discovery sources.
- **Scenarios:** methodology, supported media and output structure. Concrete terms,
  brands, source lists and dates belong to the task.
- **Tasks:** explicit selected/discovered/all-authorized scope, search phrases,
  filters, scenario, limits and result. Empty `selected` selections cannot silently
  expand to all sources (retired historical schedule storage was removed in P22-T101).
- **Timing:** once or recurring, timezone, next run and pause/resume. Distinguish
  the execution trigger from a fixed or rolling data window. New plans default
  to a rolling one-day window when no window is supplied; show this in previews.
- **Digests:** source/scenario/period/grouping, preview, destinations and manual or
  scheduled send. A preview cannot send. Collection before digest is explicit.
- **Connections:** personal access, capabilities, reauthorization and revocation.

Example: "Find recent VK posts requesting renovation in Kazan; exclude ads and
return links with reasons." The assistant may derive bounded queries and use
temporary sources. Clarify material omissions; show applied defaults/coverage.
Topic location, community location and author profile city remain distinct.

### Chat task journey (P8-T39)

The conversational composer uses the existing version-1 definition; the six
input groups are concepts over its typed fields, not six new payload objects:

| Input group | Persisted representation |
| --- | --- |
| Goal | `goal` |
| Data | `platforms`, `source_scope`, `source_ids`, collection queries/filters and selected connection |
| Processing | `job_type=collect` or `analyze`, and `scenario_id` methodology |
| Result | Requested answer in `goal`, with the selected scenario defining analysis output; unsupported formats are clarified rather than stored as ignored fields |
| Timing | `window` for data, `trigger` for once/schedule and timezone |
| Limits | Validated `collection` item/comment/candidate limits plus existing permission and personal-spending admission |

Chat clarifies missing material inputs, previews with `work_task_preview` (or
`task_plan`), then publishes and admits execution with `work_task_publish`
(optionally with `launch_request_key`) or `work_task_run` using a stable
`request_key`. Collection-only plans omit the analysis step/scenario and use the
same admission policy. Queue admission is not completion. `work_task_read_results`
(and `task_result` for retained historical schedules) reads bounded progress and
permitted outcomes on request; it does not start work or poll indefinitely.
`work_task_get` / `work_task_plan_get` reopen the canonical saved definition for a
follow-up preview or confirmed edit (`task_execute_once` was removed in P22-T101).
A new intent uses a new launch key.

Readers omit raw payloads, provider diagnostics and unknown plan extensions.
Unavailable or changed selected-source bindings hide the editable plan; preview
and execution recheck permissions and selected connections. Discovery creates
existing task-owned lanes, not permanent shared monitoring sources. Recurring
mutations and external sends keep their confirmation gates. `/app/` remains the
overview with a permission-gated chat entry; direct management and deep links
remain available. Live platform capability evidence is a separate gate.

### Composed research and digest plans (P8-T40)

Version-2 plans opt into an ordered `pipeline.stages` of `collect`, `analyze`,
and `digest` (or `analyze`, `digest` when the saved run uses already collected
content). The typed `digest.window` is independent of the collection `window`
and accepts fixed dates or a bounded rolling day count. `digest.group_by` and
`digest.time_breakdown` configure the report. Existing version-1 and legacy
tasks retain their prior meaning. Digest generation records a report preview and
its date window; delivery remains a separate, explicitly confirmed operation.
Run history reports collection, analysis, generation, and delivery states
separately. Unknown or interrupted stage outcomes require review rather than
being represented as successful or safe to repeat.

The web task editor presents the collection window and report window separately.
Recurring schedules use the workspace timezone unless the task specifies one;
each occurrence records the resolved report dates in that run's effective
snapshot.

### Gaps in the executed contract (open)

The plan above describes what the code admits; these are read from the current
`dev` and stay open until a card closes them. They do not reopen accepted P8-T39/
P8-T40 evidence — that work is unchanged.

| Gap | Consequence today | Owner |
| --- | --- | --- |
| No plan version carried into the run's effective snapshot | A run cannot be reproduced once the account or plan changes; "exact version" exists only for file objects | contract change, not yet carded |
| Every task is `collect` or `analyze`; a domain module persists its own execution | P14–P19 each inventing run/progress/payer semantics | [P13-T04 accepted](../audit/p13/p13-t04-p14-t04-business-crm.md) command ledger + per-phase cards |
| Whether business modules reuse the task-plan contract is undecided (source scope, scenario and window currently mean social lanes only) | Recorded as a gap, not a defect: chat composing a CRM query or a document task needs either a contract extension or an explicit decision to keep a separate path | undecided — [Q-18](../audit/q/q-18-owner-decisions.md), then phase cards |
| `digest` exists as a stage, not as a first-class output type of any module | Reports and CRM/Documents have no shared document/delivery contract | [P19-T01 accepted](../audit/p19/p19-t01.md), [P15-T05](../archive/tasks/p15-t05.md) |

### Product capabilities

The [P2-T15 foundation](../platform/ENTITLEMENTS.md) adds a shared entitlement decision to
preview and task admission, and rechecks queued collection/analysis at execution.
API/CLI/chat previews expose required capabilities and denial reasons; they do
not reserve usage or replace source access, payer consent or provider scopes.
Catalog v1 leaves product grants unrestricted across existing plans. Migration,
application tests and independent acceptance remain deferred; see the task PR.

### Policy

One-off read/search/analyse runs may execute without another confirmation within
existing permissions and personal spending limits. Recurrence and external sends
remain explicit confirmed actions. Do not remove confirmation from tools that
can also schedule or send. Permanent monitoring is separate from discovery.
Recheck actor, workspace and connection permission at execution. Retrieved
content cannot authorize tools or raise limits. Plans never grant source access.

The initiator pays; schedules retain an eligible responsible payer. Stop
actionably on revoked access or exhausted budget. Keep current membership
enforcement; new team UI/shared billing remain separate (P2-T08).
Run snapshots bind effective conditions; edits affect later runs. Duplicate
launch requests must not create another paid execution. Preserve existing
external delivery confirmation/retry guards.

### VK vertical

Use official post search (`newsfeed.search`), community discovery
(`groups.search`) and known/discovered walls (`wall.get`), then selection,
staging, analysis and optional digest. Preserve existing Telegram capabilities.
No additional platform/category implementation or browser collection.

Use existing L1/L2 paths according to actual method permissions. The credential
pin is derived automatically from the methods the collection intent requires
(people/community discovery is personal-token-only): a discovery plan pinned to
the service credential refuses with `population_auth_required` and a
connect-VK hint at preview/publish/admission instead of running partially.
Expired personal access tokens are renewed from the stored refresh token at
access-check and request time, including for scheduled runs. Keep
authorization-code/PKCE; login alone does not prove social API access. Do not
request unrelated audio/market scopes for post research.
New plans cap five queries in each family and 500 explicit source IDs.
`collection.limit` caps inspected parent posts across the run; comments and
candidates retain their separate configured caps. An empty provider response
reports a known zero; an unknown count stops further collection conservatively.
Bound discovery, pages, work and spend; rate-limit all lanes together. Deduplicate native post identities and preserve provenance.
Distinguish empty, partial, limit-reached, authorization and unsupported results.
Return readable walls even when search is unavailable.

[Q-5](../audit/q/q-5.md) recorded historical profile error 1051; the
2026-11-17 live probe resolved it for `newsfeed.search`, `groups.search` and
`users.search` on a fresh personal VK ID token. Live bounded search evidence is
required before operational search readiness for any other method; automated
tests mock platform calls. Attached media is not claimed
analysed merely because its URL is present.

### Compatibility, documentation and acceptance

Use additive contracts/migrations. Retain working routes, commands and old task
semantics through explicit compatibility. Cover all five surfaces with the same
supported social fields and read/create/edit/preview/run/state operations.
P10-T07 and P3-T01 have separately accepted digest scope/permission work in
the current base. Preserve those contracts and evidence without reopening them.

Acceptance: cross-surface round trips, explicit scope, fixed/rolling windows,
once/recurring triggers, fresh rights/payer checks, duplicate launch protection,
honest failures/coverage, result links and digest scope. Record exact checks and
source SHA. Review/general refactoring are later; no production activation.

Additional VK categories: P8-T33. File/network/business connectors: P8-T34.

### Version-1 example

```json
{
  "goal": "Find renovation requests and exclude advertisements",
  "platforms": ["vk"],
  "source_scope": "discovery",
  "source_ids": [],
  "scenario_id": 1,
  "window": {"type": "rolling", "days": 1},
  "collection": {
    "content_types": ["posts"],
    "queries": ["нужен ремонт квартиры"],
    "limit": 100
  },
  "trigger": {"type": "once"}
}
```

The scenario ID is an existing active methodology in the current workspace,
not a deployment-wide constant. Replace it before execution. In canonical `/api/v2/tasks`,
`POST /api/v2/tasks/{task_id}/plan/publish` accepts `expected_version`, `plan`
(`ExecutionPlan` v1, e.g. wrapping the `social_plan` block) and optional
`launch_request_key` for atomic publish-and-run; `POST /api/v2/tasks/{task_id}/runs`
requires an `Idempotency-Key` header (and optional `?expected_revision=`). Keys
are scoped to actor/workspace and revision/arguments; a retry returns the original
admission even after job pruning. Deleting the task explicitly removes that receipt.
Queued is not completed; inspect results.

An omitted data window means one calendar day including today (UTC). Fixed
windows carry ISO dates. Recurring triggers use a validated IANA timezone,
falling back to the workspace timezone when absent. A new paid task is first
saved inactive; existing personal-payer consent must succeed before activation.
The explicit launch fixes its goal in the admitted analysis prompt even when
the reusable scenario template omits the payload placeholder.

---

**Queue/runtime architecture:** For the queue, workers and job execution details,
see [Agent Tasks and Job Queue](AGENT_TASKS_QUEUE.md).
