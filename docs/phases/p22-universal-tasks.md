# P22 — Universal tasks

The [task automation contract](../product/TASK_AUTOMATION.md) defines the target model names, resource ownership, social search fields and connector-only execution.

[Product direction](../product/PRODUCT_PLAN.md#universal-tasks) · [Architecture and journeys](../product/UNIVERSAL_TASKS.md) · [Execution queue](../../ROADMAP.md#p22)

## Outcome

A person can save a deadline note, coordinate a team obligation, run social analysis or gather correspondence using one Task identity and one creation/editing flow. The task can acquire automation later. Operator installation, user authorization, task resources, optional LLM scenario, execution evidence and approval have explicit owners. External task systems own their issues and transitions.

## Implementation order

1. [P22-T01 — Task identity, ownership and human work](../audit/p22/p22-t01.md). DONE 2026-11-21 at `9d9ec4f3`. Canonical local tasks, participants and recurrence.
2. [P22-T02 — Connector capabilities, installations and account grants](../audit/p22/p22-t02.md). DONE 2026-11-21 at `f85ee56e`. Scoped resolver and explicit account bindings.
3. [P22-T03 — Task execution profiles, steps and resource bindings](../audit/p22/p22-t03.md). DONE 2026-11-21 at `95271ec1`. Versioned plans, scoped bindings and pinned methodology.
4. [P22-T04 — Run admission, scheduler and worker integration](../audit/p22/p22-t04.md). DONE 2026-11-21 at `a6c6e542`. Durable admission, scheduled occurrences and fenced read-only execution.
5. [P22-T05 — Task actions, decisions and confirmed deletion](../audit/p22/p22-t05.md). DONE 2026-11-21 at `41160197`. Actor-scoped decisions, confirmed deletion and retained run receipts.
6. [P22-T06 — Legacy ID mapping, compatibility writers and backfill](../audit/p22/p22-t06.md). Accepted at merge `3679a550`. Preserves typed legacy IDs and reconciliation evidence.
7. **P22-T07 — Unified API, CLI and AI toolset** — **DONE 2026-11-22** (`2945d17b`). Depended on P22-T03, P22-T04, P22-T05, P22-T06. [Accepted](../audit/p22/p22-t07.md).
8. [P22-T08 — Unify task navigation, labels, creation and detail views](../audit/p22/p22-t08.md). **DONE 2026-11-30** (`ba13420b`). Depends on P22-T07 and P22-T14. The automation branch consumes T22 parameters and T24 publication and run evidence.
9. [P22-T09 — Admin connector setup and task operations](../tasks/p22-t09.md). Depends on P22-T02, P22-T05, P22-T07.
10. [P22-T10 — Unify correspondence from all connected accounts by sender](../archive/tasks/p22-t10.md). **DONE** (archived; [audit](../audit/p22/p22-t10.md)). Depends on P22-T02, P22-T03, P22-T04, P22-T07.
11. [P22-T11 — External tasks and team tracker commands](../tasks/p22-t11.md). Depends on P22-T02, P22-T05, P22-T07.
12. [P22-T12 — Workspace cutover, reconciliation and legacy retirement](../tasks/p22-t12.md). Depends on P22-T06, P22-T07, P22-T08, P22-T09, P22-T10, P22-T11. The follow-up redirect also depends on P22-T15. Any legacy execution retirement additionally requires explicit owner approval, T24 runtime parity, single-dispatch verification and rollback.
13. [P22-T13 — Jira issue adapter and Slack task context](../tasks/p22-t13.md). Depends on P22-T11.
14. [P22-T14 — Task-scoped agent chat and shared transcript UI](../audit/p22/p22-t14.md). DONE 2026-11-26 at `bdae7b33`. Private task chat and bounded conversation picker.
15. [P22-T15 — Turn commitments into dated tasks with reminders](../tasks/p22-t15.md). Depends on P22-T08 and P22-T10, uses the accepted P22-T07 interface and has a soft dependency on P15-T04.
16. [P22-T16 — Sidebar sections for daily work](../audit/p22/p22-t16.md) — **DONE 2026-11-30** (`b6b6ca71`, merged
    `c18fc98e`). No hard prerequisite; supplies the structure P22-T08 and P22-T15 land in.
17. [P22-T17 — Confirmed task closure, reopening and schedule lifecycle](../audit/p22/p22-t17.md) — **DONE 2026-11-25** (`de882eed`, merged `c70cfe6c`). Confirmed close/reopen with trigger hold, schedule choice and retained receipts.
18. [P22-T18 — Task filters, calendar and rolling run results](../audit/p22/p22-t18.md) — **DONE 2026-12-01** (`10813c3d`, merged `95bb839d`). SQL predicates before pagination, calendar `deadline`/`run`/`event` distinction with pending scheduled occurrences, rolling 24-hour run window and T07 `run-window` CLI/tool parity; supplies P22-T08 and P20-T20.
19. [P22-T19 — Bound work task run and legacy resolution refusals](../audit/p22/p22-t19.md). DONE 2026-11-25 at `d8f397e6`. Bounded launch and legacy-reference refusals.
20. [P22-T20 — Page older chat messages and saved task conversations](../tasks/p22-t20.md). Follows the T14 conversation contract.
21. [P22-T21 — Budget and compact agent conversation context](../tasks/p22-t21.md). Follows the T14 conversation contract.
22. [P22-T22 — Typed canonical task automation](../audit/p22/p22-t22.md). **DONE 2026-11-29**, accepted `55749b30`. Same-ID publication and typed connector parameters are available to T08. T24 and T10 retain their remaining execution and ingestion acceptance.
23. **P22-T23 — Catalog-declared resource bindings** — **DONE 2026-11-30** (`55d316ff`). A synthetic provider binds through the catalog and existing revisions retain their credential identities. [Accepted](../audit/p22/p22-t23.md).
24. **DONE 2026-11-30** · [P22-T24 audit](../audit/p22/p22-t24.md) · `b065336d`. Canonical publication, sender grouping and paid analysis/digest accepted with synthetic provider data. Live correspondence readers and ingestion stay with T10.
25. [P22-T25 — Make triage a plan step, and let a thread become a task](../tasks/p22-t25.md). Depends on P22-T04, P22-T10, P22-T15, P22-T24. Adds the importance sort the owner asked for: triage is accepted work but is not a plan operation, reads threads the plan never creates, and its proposal has no route into a task.
26. [P22-T26 — Priority rules: sender standing and deadline pressure](../tasks/p22-t26.md). Depends on P22-T18, P22-T25, P22-T24. Adds the two automatic priority signals a person expects; content-derived difficulty is explicitly refused.
27. [P22-T27 — Connector settings live in the catalog, not in `Platform.params`](../tasks/p22-t27.md). Depends on P22-T02, P22-T23. Drops the dead JSON bag, moves provider constants into the catalog, keeps `redirect_uri` in deployment settings, and fills `PLAN_CATALOG` so a plan actually gates a connector. Does not touch the runtime map, which P22-T24 owns.
28. [P22-T28 — Make a disk folder a task source, not a settings-only listing](../tasks/p22-t28.md). Depends on P22-T03, P22-T22 and P22-T24. Adds the first non-social, non-mail operation (`disk.list_folder`), admits `DISK_FOLDER` as a binding kind (contract plus migration) and lands disk metadata in the existing file catalog. Supplied by the [automation note](../product/TASK_AUTOMATION.md), decision 4a.
30. [P22-T30 — VK search sandbox for manual query testing](../audit/p22/p22-t30.md) — **DONE 2026-12-03** (`c77c7c32`, merged `8f3f2a97`). Added read-only `/web/tasks/discovery/sandbox` over `preview_population` with `DEFAULT_DISCOVERY_KINDS`, foreign-source `403` fencing, `Cache-Control: no-store`, `{code, hint}` refusal rendering, and «Подставить в задачу» handoff into `/web/tasks/new`.

33. [P22-T33 — Task workspace and reversible assisted creation](../audit/p22/p22-t33.md) — **DONE 2026-12-01** (`f2b0afe8`, merged `ba5c9f73`). Compact task list, same-drawer creation and a reversible form-to-agent draft over the delivered T08 editor and T14 task chat; T18 filters and T10 ingestion ownership preserved.
34. [P22-T34 — Remove the external task-source entry («Из сервисов»)](../audit/p22/p22-t34.md) — **DONE 2026-12-02** (`286b8954`, merged `75a3268a`). The `/tasks/sources` browsing surface, the hub `source` filter and the Bitrix24 read-time task projection are gone; Bitrix24 stays the CRM/messaging connector.
35. [P22-T35 — Task-chat save flow](../audit/p22/p22-t35.md) — **DONE 2026-12-02** (`f00e28c9`, merged `d27d7638`). Agent drafts accept model-shaped numeric/boolean fields, confirmed task writes read as human Russian receipts, and the drawer offers «Вернуться к задаче» after a save.
36. [P22-T36 — Unified task list/calendar layout, calendar task modal, drawer scroll/icons, and quick-action route fix](../audit/p22/p22-t36.md) — **DONE 2026-12-02** (`f4f8a5a1`, merged `44a0cf39`). `/web/tasks` and `/web/tasks/calendar` share toolbar, filters, decisions, and `_task_item_card.html` modal; `/web/tasks/{id}/quick-action` unshadowed; drawer scroll, icon gaps, SVG paths, and deadline alignment fixed.
37. [P22-T37 — Guided welcome, clean creation UI, header return icon, and compact modal padding for «Создать с агентом»](../audit/p22/p22-t37.md) — **DONE 2026-12-02** (`11b5a0c7`, merged `73f90b9b`). Experiential assistant welcome with questions and options, hidden initial draft/premature save link, icon-only header back button with `[hidden]` CSS fix, and zero redundant modal/chat padding.
38. [P22-T38 — Single `/web/tasks/new` entry, substantive prompt branching, and full modal chat width](../audit/p22/p22-t38.md) — **DONE 2026-12-02** (`4a4e9765`, merged `91310a5d`). Removed `?assist=1` button and auto-jump; unified `has_substantive_task_input` across create/compose without `work_task_get` prompt leaks; fixed 300px iframe column shrink and added `static_v` on `ui.css`/`theme.css`.
40. [P22-T40 — Task edit modal/tabs/setup/actions UX, full-container detail, list click navigation, and Today social connections](../audit/p22/p22-t40.md) — **DONE 2026-12-03** (`6f49840f`, merged `23cd4867`). Moved status pills above `.task-drawer-tabs`, consolidated setup into `"Мастер настройки"`, dissolved `"Управление"`, gated `"Поручить агенту"` solely on scenario attachment (`TaskPlanRevision`), kept saves in modal with dirty-close prompts, widened `/web/tasks/{id}`, routed list titles to full container, fixed PostgreSQL `load_editor_task` session deadlock, and wired real VK/Telegram/Email status in Today connections.

T01 and T02 supply the foundations for T03. T06 owns legacy writes and migration. T07 owns the new interface namespace and command adapters. Coordinate the legacy regression fixtures at their boundary. T08, T09, T10 and T11 can implement independent surfaces after their prerequisites. T08 can use fixtures during development. Automation acceptance uses the T24 user-accessible publication path and requires no preseeded revision. T24 admits different correspondence readers in one plan. T10 groups their messages by sender across all connected accounts. T08 exposes that scope in the editor and T12 verifies the same sender history at cutover. T17 and T18 extend the accepted task contracts for the desktop prototype. P20-T20 owns the Today dashboard and consumes the T18 projections. T13 extends the provider set independently.

## Baseline examined for planning

- [Current workspace flow](../product/WORKSPACE_UX.md#tasks-as-the-universal-tool), [P20-T10 acceptance](../audit/p20/p20-t10.md), [planner phase](p16-planner-calendar.md), [social plans](../agent/AGENT_TASKS_PLAN.md) and [queue](../agent/AGENT_TASKS_QUEUE.md).
- [Connection storage](../connectors/CONNECTOR_CONFIGURATION.md), [source authority](../audit/q/q-21-source-authority.md), [product structure](../product/DESIGN.md), [documentation router](../DOCS_INDEX.md), [README](../../README.md), [business-module contracts](../product/BUSINESS_MODULES.md), [shared rules](../../AGENTS.md) and [collaboration](../process/COLLABORATION.md#tasks).
- PlannerTask, AgentTask, Job, AgentScenario, Platform, WorkspaceConnection, SourceObject, UnifiedMessage, MessageThread and BusinessCommand model definitions. Planner visibility and completion, linked assignments, social credentials and provider task projections informed the design.

Open cards describe the remaining implementation and checks. Accepted entries link to their review and verification evidence.
