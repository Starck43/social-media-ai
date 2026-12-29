Warning: truncated output (original token count: 13334)
Total output lines: 250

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
9. [P22-T09 — Admin connector setup and task operations](../audit/p22/p22-t09.md). **DONE 2026-12-12** (`3d04e78b`). Depends on P22-T02, P22-T05, P22-T07.
10. [P22-T10 — Unify correspondence from all connected accounts by sender](../archive/tasks/p22-t10.md). **DONE** (archived; [audit](../audit/p22/p22-t10.md)). Depends on P22-T02, P22-T03, P22-T04, P22-T07.
11. [P22-T11 — External tasks and team tracker commands](../audit/p22/p22-t11.md). **DONE 2026-12-13** (`45a84929`). Depends on P22-T02, P22-T05, P22-T07.
12. [P22-T12 — Workspace cutover and reconciliation](../audit/p22/p22-t12.md) — **DONE 2026-12-14**. Accepted `b9422e28`, merged `961cc4ad`. Local scheduler restarted with 46 transferred schedules and 12 source jobs paused. See P22-T84 for VK access and P22-T85 for retained legacy schedules.
13. [P22-T13 — Jira issue adapter and Slack task context](../audit/p22/p22-t13.md). **DONE 2026-12-13** (`56fdcb12`). Depends on P22-T11.
14. [P22-T14 — Task-scoped agent chat and shared transcript UI](../audit/p22/p22-t14.md). DONE 2026-11-26 at `bdae7b33`. Private task chat and bounded conversation picker.
15. [P22-T15 — Turn commitments into dated tasks with reminders](../audit/p22/p22-t15.md). **DONE 2026-12-12** (`1128288`, merged `242c33ed`). Depends on P22-T08 and P22-T10, uses the accepted P22-T07 interface and has a soft dependency on P15-T04.
16. [P22-T16 — Sidebar sections for daily work](../audit/p22/p22-t16.md) — **DONE 2026-11-30** (`b6b6ca71`, merged
    `c18fc98e`). No hard prerequisite; supplies the structure P22-T08 and P22-T15 land in.
17. [P22-T17 — Confirmed task closure, reopening and schedule lifecycle](../audit/p22/p22-t17.md) — **DONE 2026-11-25** (`de882eed`, merged `c70cfe6c`). Confirmed close/reopen with trigger hold, schedule choice and retained receipts.
18. [P22-T18 — Task filters, calendar and rolling run results](../audit/p22/p22-t18.md) — **DONE 2026-12-01** (`10813c3d`, merged `95bb839d`). SQL predicates before pagination, calendar `deadline`/`run`/`event` distinction with pending scheduled occurrences, rolling 24-hour run window and T07 `run-window` CLI/tool parity; supplies P22-T08 and P20-T20.
19. [P22-T19 — Bound work task run and legacy resolution refusals](../audit/p22/p22-t19.md). DONE 2026-11-25 at `d8f397e6`. Bounded launch and legacy-reference refusals.
20. [P22-T20 — Page older chat messages and saved task conversations](../audit/p22/p22-t20.md) — **DONE 2026-12-13** (`b6921d15`). Private history paging, saved conversations, shared drawer and model controls.
21. [P22-T21 — Budget and compact agent conversation context](../audit/p22/p22-t21.md) — **DONE 2026-12-13** (`e5f8a3bb`). Per-model conversation budgets and private transcript checkpoints.
22. [P22-T22 — Typed canonical task automation](../audit/p22/p22-t22.md). **DONE 2026-11-29**, accepted `55749b30`. Same-ID publication and typed connector parameters are available to T08. T24 and T10 retain their remaining execution and ingestion acceptance.
23. **P22-T23 — Catalog-declared resource bindings** — **DONE 2026-11-30** (`55d316ff`). A synthetic provider binds through the catalog and existing revisions retain their credential identities. [Accepted](../audit/p22/p22-t23.md).
24. **DONE 2026-11-30** · [P22-T24 audit](../audit/p22/p22-t24.md) · `b065336d`. Canonical publication, sender grouping and paid analysis/digest accepted with synthetic provider data. Live correspondence readers and ingestion stay with T10.
25. [P22-T25 — Make triage a plan step, and let a thread become a task](../audit/p22/p22-t25.md) — **DONE 2026-12-12** (`dc1a76b4`, merge `eb0cfc87`, [PR #579](https://github.com/Starck43/social-media-ai/pull/579)). Adds `messages.triage` with the `threads` port and a fail-closed scenario pin, deterministic baseline classification with counts and reasons, proposal-to-task approval with savepoint replay idempotency and an evidence link, the mail scenario selector, and T68 safe-delete junction coverage; 154 unit + 20 isolated PostgreSQL checks, empty schema diff.
26. [P22-T26 — Priority rules: sender standing and deadline pressure](../audit/p22/p22-t26.md) — **DONE 2026-12-13**
27. [P22-T27 — Connector settings live in the catalog, not in `Platform.params`](../audit/p22/p22-t27.md) — **DONE 2026-12-04** (`7def7b55`, merged `a3206906`). Dropped the dead JSON bag, moved provider constants into the catalog, kept `redirect_uri` in deployment settings, and filled `PLAN_CATALOG` so a plan refuses an ungranted connector at the connect route. Did not touch the runtime map.
28. [P22-T28 — Make a disk folder a task source, not a settings-only listing](../audit/p22/p22-t28.md) — **DONE 2026-12-11** (`735c0920`, merged `dbf18161`). Depends on P22-T03, P22-T22 and P22-T24. Adds the first non-social, non-mail operation (`disk.list_folder`), admits `DISK_FOLDER` as a binding kind (contract plus migration) and lands disk metadata in the existing file catalog. Supplied by the [automation note](../product/TASK_AUTOMATION.md), decision 4a.
30. [P22-T30 — VK search sandbox for manual query testing](../audit/p22/p22-t30.md) — **DONE 2026-12-03** (`c77c7c32`, merged `8f3f2a97`). Added read-only `/web/tasks/discovery/sandbox` over `preview_population` with `DEFAULT_DISCOVERY_KINDS`, foreign-source `403` fencing, `Cache-Control: no-store`, `{code, hint}` refusal rendering, and «Подставить в задачу» handoff into `/web/tasks/new`.

33. [P22-T33 — Task workspace and reversible assisted creation](../audit/p22/p22-t33.md) — **DONE 2026-12-01** (`f2b0afe8`, merged `ba5c9f73`). Compact task list, same-drawer creation and a reversible form-to-agent draft over the delivered T08 editor and T14 task chat; T18 filters and T10 ingestion ownership preserved.
34. [P22-T34 — Remove the external task-source entry («Из сервисов»)](../audit/p22/p22-t34.md) — **DONE 2026-12-02** (`286b8954`, merged `75a3268a`). The `/tasks/sources` browsing surface, the hub `source` filter and the Bitrix24 read-time task projection are gone; Bitrix24 stays the CRM/messaging connector. Direction update 2026-12: external work returns as a connector-gated `crm` task type, not as a browsing page — see [P22-T75](../archive/tasks/p22-t75.md); the removal itself stands.
35. [P22-T35 — Task-chat save flow](../audit/p22/p22-t35.md) — **DONE 2026-12-02** (`f00e28c9`, merged `d27d7638`). Agent drafts accept model-shaped numeric/boolean fields, confirmed task writes read as human Russian receipts, and the drawer offers «Вернуться к задаче» after a save.
36. [P22-T36 — Unified task list/calendar layout, calendar task modal, drawer scroll/icons, and quick-action route fix](../audit/p22/p22-t36.md) — **DONE 2026-12-02** (`f4f8a5a1`, merged `44a0cf39`). `/web/tasks` and `/web/tasks/calendar` share toolbar, filters, decisions, and `_task_item_card.html` modal; `/web/tasks/{id}/quick-action` unshadowed; drawer scroll, icon gaps, SVG paths, and deadline alignment fixed.
37. [P22-T37 — Guided welcome, clean creation UI, header return icon, and compact modal padding for «Создать с агентом»](../audit/p22/p22-t37.md) — **DONE 2026-12-02** (`11b5a0c7`, merged `73f90b9b`). Experiential assistant welcome with questions and options, hidden initial draft/premature save link, icon-only header back button with `[hidden]` CSS fix, and zero redundant modal/chat padding.
38. [P22-T38 — Single `/web/tasks/new` entry, substantive prompt branching, and full modal chat width](../audit/p22/p22-t38.md) — **DONE 2026-12-02** (`4a4e9765`, merged `91310a5d`). Removed `?assist=1` button and auto-jump; unified `has_substantive_task_input` across create/compose without `work_task_get` prompt leaks; fixed 300px iframe column shrink and added `static_v` on `ui.css`/`theme.css`.
40. [P22-T40 — Task edit modal/tabs/setup/actions UX, full-container detail, list click navigation, and Today social connections](../audit/p22/p22-t40.md) — **DONE 2026-12-03** (`6f49840f`, merged `23cd4867`). Moved status pills above `.task-drawer-tabs`, consolidated setup into `"Мастер настройки"`, dissolved `"Управление"`, gated `"Поручить агенту"` solely on scenario attachment (`TaskPlanRevision`), kept saves in modal with dirty-close prompts, widened `/web/tasks/{id}`, routed list titles to full container, fixed PostgreSQL `load_editor_task` session deadlock, and wired real VK/Telegram/Email status in Today connections.
41. [P22-T41 — Task editing and management controls](../audit/p22/p22-t41.md) — **DONE 2026-12-04** (`69e6416b`, merged `643afad0`, [PR #549](https://github.com/Starck43/social-media-ai/pull/549)). Interactive pills and management tabs, encrypted pause attribution, collaborators, atomic saves, permission-filtered plans and scenario-aware scheduling; 53 source/browser + 15 PostgreSQL checks passed.
42. [P22-T42 — Task action menu icons and scenario-aware quick action](../audit/p22/p22-t42.md) — DONE 2026-12-12; accepted `d663bfdf`, command menus follow the UI guide and preserve paused scenario-less tasks.
43. [P22-T43 — Account-first settings and removal of low-value blocks](../audit/p22/p22-t43.md) — **DONE 2026-12-06** (`9fd1b116`, merged `4df8baa8`). Settings entry opens «Мой аккаунт» and unknown/legacy tabs fall back there; the duplicated intro line, the start-page picker and its whole feature, the «Каталог интеграций» hero and the raw capability-policy JSON are removed; workspace/agent forms use the shared `ui-control`/`ui-button-primary` and app radius/colour tokens. O-2 superseded: «Сегодня» is always the start page.
44. [P22-T44 — Phrase preview honours the selected source types](../audit/p22/p22-t44.md) — **DONE 2026-12-06** (`b8534b40`, merged `76758108`). The «Проверить совпадения в VK» request now forwards the checked «Типы источников» and the route maps them through the same flags as task creation, so a «Группа»-only task returns communities only; explicit sandbox `kinds` still win.
45. [P22-T45 — Connect VK where it is needed and renew the hourly token](../audit/p22/p22-t45.md)
46. [P22-T46 — One-command self-host install for a third party](../audit/p22/p22-t46.md) — **DONE 2026-12-06** (`e4c3ba32`). `scripts/ops/selfhost_install.py` sequences the documented production path for a fresh VPS: private env generation, HEAD image pinned to the GHCR digest, one migration, the interactive `first_install` owner prompt, then `deploy_vps.sh` and `/readyz`; `--runtime`, `--target staging`, `--resume` and `--dry-run` are bounded, and `--resume` refuses a completed install. 23 focused tests and the deployment contract checks pass.
 — **DONE 2026-12-06** (`9927522c`, merged `46768b1f`, master `8f84d99c`). The canonical selected-connection path renews an expired personal token once before denying it, and the wizard, preview error and run-progress surfaces link to `/connections/vk/authorize` in a new tab.

T01 and T02 supply the foundations for T03. T06 owns legacy writes and migration. T07 owns the new interface namespace and command adapters. Coordinate the legacy regression fixtures at their boundary. T08, T09, T10 and T11 can implement independent surfaces after their prerequisites. T08 can use fixtures during development. Automation acceptance uses the T24 user-accessible publication path and requires no preseeded revision. T24 admits different correspondence readers in one plan. T10 groups their messages by sender across all connected accounts. T08 exposes that scope in the editor and T12 verifies the same sender history at cutover. T17 and T18 extend the accepted task contracts for the desktop prototype. P20-T20 owns the Today dashboard and consumes the T18 projections. T13 extends the provider set independently.

- [P22-T179](../audit/p22/p22-t179.md) — DONE 2026-12-29. Confirmed participant and search-query edits in CLI and chat (e6e3f70e9).

- [P22-T180](../audit/p22/p22-t180.md) — DONE 2026-12-29. Public landing, worked examples and plan limits, with the private app kept at `/web/` ([PR #782](https://github.com/Starck43/social-media-ai/pull/782), merged `bea3c0b0`).

## Baseline examined for planning

- [Current workspace flow](../product/WORKSPACE_UX.md#tasks-as-the-universal-tool), [P20-T10 acceptance](../audit/p20/p20-t10.md), [planner phase](p16-planner-calendar.md), [social plans](../agent/AGENT_TASKS_PLAN.md) and [queue](../agent/AGENT_TASKS_QUEUE.md).
- [Connection storage](../connectors/CONNECTOR_CONFIGURATION.md), [source authority](../audit/q/q-21-source-authority.md), [product structure](../product/DESIGN.md), [documentation router](../DOCS_INDEX.md), [README](../../README.md), [business-module contracts](../product/BUSINESS_MODULES.md), [shared rules](../../AGENTS.md) and [collaboration](../process/COLLABORATION.md#tasks).
- PlannerTask, AgentTask, Job, AgentScenario, Platform, WorkspaceConnection, SourceObject, UnifiedMessage, MessageThread and BusinessCommand model definitions. Planner visibility and completion, linked assignments, social credentials and provider task projections informed the design.

Open cards describe the remaining implementation and checks. Accepted entries link to their review and verification evidence.

47. [P22-T47 — Task run progress, bounded history and schedule-driven lifecycle](../audit/p22/p22-t47.md). DONE 2026-12-06 at `c9af1772` (source `ff1560aa`, PR [#564](https://github.com/Starck43/social-media-ai/pull/564)). Run progress, bounded history and schedule-driven lifecycle.
48. [P22-T48 — Source management from settings and the task wizard](../audit/p22/p22-t48.md). DONE 2026-12-07 at `89c318fd` (source `96aec2ec`). Wizard and settings source dialogs, explicit linked tasks, VK authorization.

49. [P22-T49 — Group dashboard runs, explain waiting and retry scenarios](../audit/p22/p22-t49.md). DONE 2026-12-06 at `ac04ec91` (source `28336c7a`, PR [#565](https://github.com/Starck43/social-media-ai/pull/565)). Grouping before limit, truthful waiting/retry UI and safe pending-run replacement.

50. [P22-T50 — Finish the task dialog/run split and the admin console links](../audit/p22/p22-t50.md) — **DONE 2026-12-07** (`aefad9df`). The shell «Администрирование» link targets the mounted `/admin` console and has a rendered-template test; the delegation-split remainder landed concurrently as `0f0401ac`.
51. [P22-T51 — Fix task setup wizard, full edit form, collection periods, multi-platform selection and agent draft handoff](../audit/p22/p22-t51.md) — **DONE 2026-12-08** (`74929fc4`, migration `0166` `795be2f7`, merge `08f6b2b5`, [PR #568](https://github.com/Starck43/social-media-ai/pull/568)). Accurate bound source types, `since`/`fixed` periods with L1/L2 dedup, custom scenario `listbox` + collect-only gating, direct Schedule save, full Edit tab, draft choice block + `last_error` handoff, `PlatformType.MAX` enum/migration (`0166`) & catalog; 60 DB-backed + 166 unit/Playwright checks passed.
52. [P22-T52 — Retire dead templates and the legacy task web surface](../audit/p22/p22-t52.md) — **DONE 2026-12-07** (`d8a8a7fa`, merge `05cacd73`, [PR #567](https://github.com/Starck43/social-media-ai/pull/567)). Eight dead templates, legacy task pages/handlers, job-modal endpoints and no-caller source endpoints removed; agent-only hub ends at 403; 273 scoped checks passed.

53. [P22-T53 — Task launch modal with live phases and outcome notification](../audit/p22/p22-t53.md) — **DONE 2026-12-07** (`5b34ace6`, merge `9dbc6c3d`, [PR #566](https://github.com/Starck43/social-media-ai/pull/566)). Shared pinned phases, per-run background observation, bounded notifications and progressive form fallback; 101 focused checks passed.

54. [P22-T54 — Fullscreen task results modal for conclusions and collected posts](../audit/p22/p22-t54.md) — **DONE 2026-12-10** (`8f08f67d`, merge `8f91cda4`, [PR #569](https://github.com/Starck43/social-media-ai/pull/569)). Title click opens the results dialog while editing stays on «Изменить задачу»; scenario tasks show chronological conclusions with expandable raw posts and collect-only tasks show the collected publications, behind typed section adapters and the existing tenant/permission checks; real-PostgreSQL projection/chronology/permission scenarios pass.

55. [P22-T55 — Per-task digest subscription with background delivery](../audit/p22/p22-t55.md) — **DONE 2026-12-10** (`3f7e01bb`, merge `1ba51e6d`, [PR #571](https://github.com/Starck43/social-media-ai/pull/571)). One workspace subscription per task with its own AgentTask schedule, identity-receipt watermark delivery over the existing checkpoint transport, and the legacy `social.digest` step degraded to partial; migration `0167`; 55 focused checks passed on PostgreSQL.

56. [P22-T56 — Digest control center on `/digests` and task linkage](../audit/p22/p22-t56.md) — **DONE 2026-12-10** (`92f355f3`, merge `589fb226`, [PR #574](https://github.com/Starck43/social-media-ai/pull/574)). `/digests` is the per-task subscription control center (list/toggle/add/edit/history/preview/send-now) over the P22-T55 contract; task card and results show a read-only digest linkage, Channels stays transport-only, and the P8-T11 delivery panel at `/digests#delivery` is preserved; 128 focused checks + 14 subtests passed on PostgreSQL.

57. [P22-T57 — Results side drawer and engagement details](../audit/p22/p22-t57.md) — **DONE 2026-12-10** (`e7e508dd`, merge `91ce6f22`, [PR #573](https://github.com/Starck43/social-media-ai/pull/573)). Results open in a right-side (phone fullscreen) drawer; every result list is newest-first with sort controls removed; saved reaction people and same-run saved comments expand in native disclosures; `source:view` and per-run source checks fail closed without leaking engagement.

58. [P22-T58 — Task result deletion and configurable analysis/raw retention](../audit/p22/p22-t58.md) — **DONE 2026-12-11** (`1e80c1ff`, tested `44d803cb`, merge `0bc55286`, migration `0168`, [PR #576](https://github.com/Starck43/social-media-ai/pull/576)). Delete analysis results or collect-only raw publications from the task results drawer behind confirmation, CSRF/RBAC and producer-job provenance checks (`AIAnalytics.producer_job_id`, `CollectedItem.run_id`, locked `Source` binding check), preserving shared/unattributed/other-task data; persisted `/web/settings` workspace retention overrides (`tenants.analysis_retention_days`, `tenants.raw_retention_days`) enforced by `prune_result_overrides`.

62. [P22-T62 — Scenario-driven collection, per-post persistence, lazy VK engagement loading, and task card Results tab](../audit/p22/p22-t62.md) — **DONE 2026-12-11** (`bb2520fb`, merge `11d6e373`, follow-ups `bddfee39` and `0d35d1b2`). Scenario-driven collection defaults + editor checkboxes; per-post `reaction_people` persistence on `CollectedItem.metrics`; lazy VK engagement loading (`GET /web/tasks/{id}/results/engagement`) with reaction icons and VK error 212 reporting; «Результаты» tab in `task_hub_detail.html` reusing the shared results partial and lightbox.

63. [P22-T63 — Results per-item deletion, manager delete rights, cascade task deletion, and engagement UX](../audit/p22/p22-t63.md) — **DONE 2026-12-11** (`23d7f6a3`, tested `9b5e4bd9`, merge `2c370dd6`, [PR #577](https://github.com/Starck43/social-media-ai/pull/577)). Per-analysis «Удалить» beside «Открыть в аналитике ↗» and per-post «Удалить» after `просм.:` with confirmation and modal/embedded refresh; `manager` granted `aianalytics.delete`, `collecteditem.view`, `collecteditem.delete`; confirmed hard cascade deletion of tasks, runs, jobs, triggers, revisions, digest subscriptions/schedules, backfill records, conversations, and task-owned results (detaching surviving occurrences and preserving shared data); compact responsive expanded engagement layout with vertical left border, 10-item «Показать ещё» pagination, and removal of redundant «Смотреть видео ↗» link on poster thumbnails.

64. [P22-T64 — Results viewer: paged manual-analysis posts, video player and media slider](../audit/p22/p22-t64.md) — **DONE 2026-12-11** (`54575efd`, merge `81897209`). Every results post list (conclusion, digest, unanalyzed, collected) renders its first 10 posts with lazy `IntersectionObserver` continuation and a «Показать ещё (N)» fallback; additive `GET /web/tasks/{id}/results/posts` and `…/results/video` routes; direct videos play natively and VK page videos resolve on demand through the run's VK binding into an allowlisted `video_ext.php` iframe; the custom lightbox became a photo+video slider with counter, thumbnails, swipe, keyboard navigation and media teardown on change/close.

65. [P22-T65 — Unique analysis coverage (>cap media dedup), readable task results, and Web/CLI/Chat task parity](../audit/p22/p22-t65.md) — **DONE 2026-12-11** (`f0f14e50`, tested `cead0177`, merge `e1be5631`). Fixed permanent re-analysis of posts exceeding `MAX_MEDIA_SAMPLE_URLS` (6) by keeping single-post >cap covered hashes receipted while preserving honest `media_sampled` coverage metadata and deferring unsampled multi-post batches; added `CollectedItem` retirement and attempt tracking to canonical `analyze_posts`; introduced bounded JSON-safe `task_results_data` across API v2, CLI `worktasks task-results`, and `work_task_read_results`; achieved 1:1 Web/API v2/CLI/Cha…1334 tokens truncated… **DONE 2026-12-13** · `7989c3c84dfb8a5eaa277dfe3ef303127177bc25`. The editor combines stub search and explicit HTTP URLs with pinned scenario analysis and citations from successful fetches. Live search (O-5) and browser rendering (P20-T05) remain separate.

72. [P22-T72 — Automatic chat reasoning levels](../audit/p22/p22-t72.md) — **DONE 2026-12-13**. Discover supported levels when adding a model and preserve manual corrections.

73. [P22-T73 — Import model metadata](../audit/p22/p22-t73.md) — **DONE 2026-12-13**. One catalog read for limits, capabilities, reasoning and representable rates on creation.

74. [P22-T74 — Visible reasoning levels](../audit/p22/p22-t74.md) — **DONE 2026-12-13**. Choose effort directly in the chat composer.
75. [P22-T75 — CRM task type: connector-gated creation, own toolset and scenario group](../archive/tasks/p22-t75.md) — R1/R2 merged and R3-mock accepted 2026-12-13 (`ac2cc290`, merged `a7c71139`); R3-live writes stay at the owner's portal gate with the audit caveats tracked in [ROADMAP](../../ROADMAP.md#accepted-with-reservations--tracked-caveats). Depends on P22-T11 (contract layer), P22-T02, P14. Re-opens the P22-T34 subject with a task-type approach.
76. [P22-T76 — Shared model picker](../audit/p22/p22-t76.md) — **DONE 2026-12-13**. Reasoning in the model detail pane, separate scenario depth and unified Models settings.
77. [P22-T77 — Models settings layout](../audit/p22/p22-t77.md) — **DONE 2026-12-13**. Compact model controls, provider disclosures and weighted call success bars.
78. [P22-T78 — Provider drawer and chat health](../audit/p22/p22-t78.md) — **DONE 2026-12-13**. Accepted `91aba051`. Provider editing and tests in a right drawer, model switches and call health in chat.
79. [P22-T79 — Interactive model sidebar](../audit/p22/p22-t79.md) — **DONE 2026-12-13**. Accepted `be52576a`. In-place model checks, modal feedback and a single provider save.
80. [P22-T80 — Task drawer: agent instructions and versions](../audit/p22/p22-t80.md) — **DONE 2026-12-13** (`a6e4647`, merged `d84138c7`; follow-up notes closed by #607 `d757caab`, merged `d951f30b`). Responsive task workspace, instruction history and measured run-phase progress; [authenticated local smoke completed](../audit/p22/p22-t80.md#authenticated-local-smoke).
81. [P22-T81 — Task run authorization recovery](../audit/p22/p22-t81.md) — **DONE 2026-12-14**. Accepted `b8a34bdd`, merged `1b050ee5`. The modal directs the run principal to the failed provider. Ambiguous failures open Connections.
82. [P22-T82 — Operator job queue in SQLAdmin](../audit/p22/p22-t82.md) — **DONE 2026-12-14**. Accepted `f665f61d`, merged `b61ea79b`. Retired the user Jobs queue and moved redacted diagnostics and protected per-job controls into SQLAdmin.
83. [P22-T83 — Embedded task chat layout and message deletion](../audit/p22/p22-t83.md) — **DONE 2026-12-14**. Accepted `179259bc`, merged `f4ca180d`. Aligned the embedded chat and verified confirmed message deletion stays within the selected conversation.
84. [P22-T84 — Personal VK history and cross-account verification](../tasks/p22-t84.md). Owner deferred live checks until method access and explicit consent.
85. [P22-T85 — Retained schedule reconciliation and final retirement](../audit/p22/p22-t85.md) — **DONE with reservations 2026-12-28**. See [T96 synthetic evidence](../audit/p22/p22-t96.md) · [T97](../audit/p22/p22-t97.md) · [T98](../audit/p22/p22-t98.md) · [T99](../audit/p22/p22-t99.md) · [T100](../audit/p22/p22-t100.md) · [T101, DONE 2026-12-26](../audit/p22/p22-t101.md). The [T105 disposition](../audit/p22/p22-t105.md) preserves both inactive sources.

## Non-social task kinds

[Rollout and evidence boundaries](../product/TASK_TYPE_ROLLOUT.md). The queue owns status and priority; parallel first increments must use disjoint paths. Existing rollout and live-account gates remain separate.

86. [P22-T86 — Typed task kinds and source eligibility](../audit/p22/p22-t86.md). **DONE** (2026-12-14).
87. [P22-T87 — Provider-ready public web discovery (O-5 off by default)](../audit/p22/p22-t87.md). **DONE** (2026-12-14).
88. [P22-T88 — Web research as a selectable task source](../audit/p22/p22-t88.md). **DONE** (accepted `e4c29de5`, [#644](https://github.com/Starck43/social-media-ai/pull/644)).
89. [P22-T89 — Read-only messenger and mail history intake](../audit/p22/p22-t89.md). **DONE** (accepted `9f010fcf`, [#645](https://github.com/Starck43/social-media-ai/pull/645)). Bounded metadata via injected readers; no default live readers.
90. [P22-T90 — Channel-aware correspondence timeline and task context](../audit/p22/p22-t90.md). **DONE** (2026-12-15, `655776a4`). Depends on T86, T89.
91. [P22-T91 — Built-in document operations on permitted inputs](../audit/p22/p22-t91.md). **DONE** (2026-12-15, `944aa29f`).
92. [P22-T92 — Documents, Files and Knowledge task entry points](../audit/p22/p22-t92.md). **DONE** (2026-12-15, `9181c7a2`). Depends on T86, T91.
93. [P22-T93 — Authorized work and calendar sources for task types](../audit/p22/p22-t93.md). **DONE** (2026-12-15, `428231fb`). Depends on T86.
94. [P22-T94 — Remaining menu journeys: explicit ready and unavailable states](../audit/p22/p22-t94.md). **DONE** (2026-12-15).
    - [P22-T94-F1 — Task navigation and mobile parity](../audit/p22/p22-t94-f1.md). **DONE** (2026-12-15, `7f5895e4`). Pinned Tasks follows canonical list access. Sources placement was superseded by T102.
    - [P22-T94-F2 — Persist immutable Cases comparisons](../audit/p22/p22-t94-f2.md). **DONE** (2026-12-18 MSK, `b9a7af49`). Internal storage and calculation only.
    - [P22-T94-F3 — Today first-task prompt from visible canonical tasks](../audit/p22/p22-t94-f3.md). **DONE** (2026-12-16 MSK, `aca9122a`).
    - [P22-T94-F4 — Create tasks and discuss saved analyses](../audit/p22/p22-t94-f4.md). **DONE** (2026-12-16, `f358349a`).
    - [P22-T94-F6 — Discuss saved scenarios from their cards](../audit/p22/p22-t94-f6.md). **DONE** (2026-12-15, `72da6839`).
    - [P22-T94-F7 — Cases comparison workspace and version-bound approvals](../audit/p22/p22-t94-f7.md). **DONE** (2026-12-24 MSK; accepted `5535bc7d`, integrated `8e1d5cc8`, [#752](https://github.com/Starck43/social-media-ai/pull/752)). No external purchase or provider rollout.
95. [P22-T95 — Image generation as a typed draft artifact operation](../audit/p22/p22-t95.md). **DONE** (2026-12-15, `28d86eb0`). Depends on T86.
96. [P22-T96 — Source isolation and independent lifetime](../audit/p22/p22-t96.md). **DONE** (2026-12-16 MSK; Variant A only, effective on verified #669 landing). Accepted C9 rehearsal `241118f4`; archived exact C6/C8/C9 evidence, no private activation or migration integration.
97. [P22-T97 — Independent maintenance identity and bounded dispatch](../audit/p22/p22-t97.md). **DONE** (2026-12-16 MSK, accepted `cfefb2dc`, merged `b260b945`). Numbered 0177–0178, bounded maintenance checks and claim-bound payer consent; no production rollout.
98. [P22-T98](../audit/p22/p22-t98.md) — Subscription schedules and signed morning briefs. **DONE** (2026-12-17 MSK, accepted `f726a19f`, merged `923474ce`). Scheduled code only; rollout remains OFF and T98-F7 is separate.
    - [P22-T98-F7](../audit/p22/p22-t98-f7.md) — DONE 2026-12-28. Confirmed early delivery and 30-day receipts at `1e279561d`. Activation remains OFF. [Archived card](../archive/tasks/p22-t98-f7.md).
99. [P22-T99 — Native effects and authorized action history](../audit/p22/p22-t99.md) — **DONE 2026-12-19** (accepted `583d3244`, integrated `fe945e06`). Isolated trigger, settlement and reversal evidence. Live transition remains with T85.
100. [P22-T100 — Canonical commands and Web parity](../audit/p22/p22-t100.md) — **DONE 2026-12-20** (104fdc93). Retired schedule writes and launches at the old entry points. T85 and T101 retain operational and storage migration.
101. [P22-T101](../audit/p22/p22-t101.md) — DONE 2026-12-26. Retired historical schedule storage and renamed social sources at `5e38c8b70`.
102. [P22-T102 — Source catalog, checks and agent entry points](../audit/p22/p22-t102.md). **DONE** (2026-12-15, `01e86bd1`). Sources lives under Agent. Settings owns credentials.
103. [P22-T103 — Source detail overview and shared editor controls](../audit/p22/p22-t103.md). **DONE** (2026-12-15, `99fe33a3`). The page and dialog show collection readiness, access and task links and share the editor controls.
104. [P22-T104 — Source catalog and detail UI polish, actions menu, dependent settings, and desktop sidebar](../audit/p22/p22-t104.md). **DONE** (2026-12-15, `3be041df`). Catalog filter pills, transparent tables/settings, «Действия» menu, consistent modal open, fail-closed/legacy-safe dependent field validation, inline «Активен» switch, and full-height desktop right sidebar.
105. [P22-T105 — Private VK SEARCH](../audit/p22/p22-t105.md) — **CLOSED 2026-12-28**. Owner retired the transfer request for two test sources. Keep both inactive. Create new task-owned searches independently.
106. [P22-T106 — VK deployment callback and password defaults](../audit/p22/p22-t106.md). **DONE** (2026-12-16, `07e62acd`). Derive callbacks from the public URL and resolve the documented password minimum per environment.
107. [P22-T107 — Deployment settings cleanup](../audit/p22/p22-t107.md). **DONE** (2026-12-16, `b0320e05`). Removed nine inactive settings and honored shorter production access token lifetimes.
108. [P22-T108 — In-place source connections and usage](../audit/p22/p22-t108.md). **DONE** (2026-12-16, `b2aa6825`, merge `8bc0be91`). Six service dialogs, separate VK sandbox, task usage badges and bounded diagnostics.
109. [P22-T109 — Source detail and account menu](../audit/p22/p22-t109.md). **DONE** (2026-12-16, `8295eb78`). Shared source metrics, in-place VK reconnect and compact personal limits.
110. [P22-T110 — Source catalog and connections](../audit/p22/p22-t110.md). **DONE** (2026-12-16, `2d6adbc4`). Verified service states, compact access and task counts, contextual editor returns.

111. [P22-T111](../audit/p22/p22-t111.md) — DONE 2026-12-16. Offline shell and workspace checks restored at `c0ddef5f`, integrated `c1095fca`.
112. [P22-T112](../audit/p22/p22-t112.md) — DONE 2026-12-16. Calendar and Slack connections in Settings and Sources, accepted `349643bd`, merged `d4413081`.
113. [P22-T113](../audit/p22/p22-t113.md) — DONE 2026-12-16. Admin confirmation pins the reviewed plan and reuses its run key at `415d667f`, integrated `ab690506`.
114. [P22-T114](../audit/p22/p22-t114.md) — DONE 2026-12-27. Optional confirmed calendar events for manual tasks at `2e10fe06b`. [Archived card](../archive/tasks/p22-t114.md).
115. [P22-T115](../audit/p22/p22-t115.md) — DONE 2026-12-16. Source sidebar task links and readiness at `24c91a49`, integrated `5e533b02`.
116. [P22-T116](../audit/p22/p22-t116.md) — DONE 2026-12-16. Chat status and uniform icon actions at `fb5f5150`.
117. [P22-T117](../audit/p22/p22-t117.md) — DONE 2026-12-16. Personal notifications, category preferences and scoped acknowledgement at `e6c8b6b6`, integrated `fe4c5adb`.
118. [P22-T118](../audit/p22/p22-t118.md) — DONE 2026-12-16. Preference constraint compatibility at `9b84731f`, merged `b8a90517`. Local public and test_schema verified at 0183.
119. [P22-T119](../audit/p22/p22-t119.md) — DONE 2026-12-19. Actor-owned Telegram discovery, bounded collection and staging; accepted `daacd1f9`, integrated `75a2ae81`. Synthetic evidence only; no activation.
120. [P22-T120](../audit/p22/p22-t120.md) — DONE 2026-12-20. One confirmation for paid publication and immediate launch. Accepted `82e64e64`, integrated `1eddb4e2`. Worker outcome tracked separately in ROADMAP.
    - [P22-T120-F1](../audit/p22/p22-t120-f1.md) — DONE 2026-12-24. Web-analysis output limits and exact Job journal attribution. Accepted `8b2a2bce`, integrated `7bf36842`. Historical run diagnosis remains separate.

124. [P22-T124 — Responsive shared model picker](../audit/p22/p22-t124.md). **DONE** (2026-12-20; accepted `87ae4433`, integrated `21275140`, [#719](https://github.com/Starck43/social-media-ai/pull/719)).
125. [P22-T125](../audit/p22/p22-t125.md) — DONE 2026-12-20. Canonical task numbers and private draft setup link. Accepted `8df0497e`, integrated `697b5586`.
126. [P22-T126 — Empty-section service panel audit fixes](../audit/p22/p22-t126.md). **DONE** (2026-12-20; accepted `7c140692`, integrated `8451bf58`, [#722](https://github.com/Starck43/social-media-ai/pull/722)).
127. [P22-T127 — Readable saved answers and task-scoped downloads](../audit/p22/p22-t127.md). **DONE** (2026-12-20; accepted `535d0667`, integrated `e43129cf`, [#723](https://github.com/Starck43/social-media-ai/pull/723)). Selected-result deletion is separate and was not delivered.
128. [P22-T128 — Save the chat model without reloading the conversation](../audit/p22/p22-t128.md). **DONE** (2026-12-20; accepted `01f41e86`, integrated `ff5275b5`, [#724](https://github.com/Starck43/social-media-ai/pull/724)).
129. [P22-T129 — Clarify digest destinations and surface source connectors](../audit/p22/p22-t129.md). **DONE** (2026-12-20; UI only, accepted `25d5c9dc`, integrated `951e505e`, [#728](https://github.com/Starck43/social-media-ai/pull/728)).
130. [P22-T130 — Evidence drawer and inline controls](../audit/p22/p22-t130.md). **DONE** (2026-12-20; accepted `ce822c6c`, integrated `071362cf`, [#727](https://github.com/Starck43/social-media-ai/pull/727)).
131. [P22-T131 — Shared monitoring result confirmation](../archive/tasks/p22-t131.md). **DONE**. [Audit](../audit/p22/p22-t131.md).
132. [P22-T132 — Personal Today briefing and actionable dashboard](../audit/p22/p22-t132.md). **DONE** (2026-12-21; accepted `a0c80144`, integrated `1e587bdc`, [#732](https://github.com/Starck43/social-media-ai/pull/732)).
133. [P22-T133 — First-step view for a verified empty Today workspace](../audit/p22/p22-t133.md). **DONE** (2026-12-21; accepted `20199470`, integrated `87f9a424`, [#735](https://github.com/Starck43/social-media-ai/pull/735)).
134. [P22-T134 — Compact actions for a saved result](../audit/p22/p22-t134.md). **DONE** (2026-12-21; accepted `e50e9d09`, integrated `1ebf7647`, [#736](https://github.com/Starck43/social-media-ai/pull/736)).
135. [P22-T135 — Task scenario and contextual operations panel](../audit/p22/p22-t135.md). **DONE** (2026-12-21; accepted `a36328c2`, integrated `df8e6921`, [#738](https://github.com/Starck43/social-media-ai/pull/738)).
136. [P22-T136 — Shared style regressions after #737](../audit/p22/p22-t136.md). **DONE** (2026-12-21; accepted `8781e30c`, integrated `975c3c15`, [#739](https://github.com/Starck43/social-media-ai/pull/739)).
137. [P22-T137 — Analytics heading hierarchy and exact task actions](../archive/tasks/p22-t137.md). **DONE**. [Audit](../audit/p22/p22-t137.md).
138. [P22-T138 — Today dashboard layout redesign](../audit/p22/p22-t138.md). **DONE** (2026-12-22; accepted `d29de6f7`, integrated `f3e88930`).
139. [P22-T139 — Task editor scenario block and instructions icon](../audit/p22/p22-t139.md). **DONE** (2026-12-22; accepted `cbd37975b`, integrated `ab714a081`).
    - [P22-T139-F1 — Scenario header and stable choice chips](../audit/p22/p22-t139-f1.md). **DONE** (2026-12-22; accepted `4dbd1f399`, integrated `4d389a88d`).
140. [P22-T140 — Quiet VK renewal for canonical task runs](../audit/p22/p22-t140.md). **DONE** (2026-12-23; accepted `54d9d1b5`, integrated `5ce09450`, [#749](https://github.com/Starck43/social-media-ai/pull/749)).
    - [P22-T140-F1 — Hide reconnect warnings for auto-renewable VK tokens (`renewal_unverified`)](../audit/p22/p22-t140-f1.md). **DONE** (2026-12-24; accepted `f26884f4c`, integrated `f14669cdc`). [Archived card](../archive/tasks/p22-t140-f1.md).
141. [P22-T141 — Today dashboard, workspace switcher and session continuity UX refinements](../audit/p22/p22-t141.md). **DONE** (2026-12-24; accepted `2a85cc0db`, integrated `58f3be5e6`). [Archived card](../archive/tasks/p22-t141.md).
    - [P22-T141-F1 — Fix new-task dock context conflict, scheduled-run plan state and Today UI polish](../audit/p22/p22-t141-f1.md). **DONE** (2026-12-26; accepted `3ac92b1e5`, integrated `ad279b964`). [Archived card](../archive/tasks/p22-t141-f1.md).
142. [P22-T142 — Task list run state: upward action menu, failure reason, restart, status borders](../audit/p22/p22-t142.md). **DONE** (2026-12-24; accepted `68b1ca5ba`, integrated `origin/dev`).
143. [P22-T143 — Contextual source onboarding and lean source catalog](../audit/p22/p22-t143.md). **DONE** (2026-12-24; accepted `17aede64`, merged `74bf8304`, [#753](https://github.com/Starck43/social-media-ai/pull/753)).
144. [P22-T144 — Mobile shell navigation and drawer](../audit/p22/p22-t144.md). **DONE** (2026-12-24; accepted `2b550eb4`, merged `b824af72`, [#754](https://github.com/Starck43/social-media-ai/pull/754)).
145. [P22-T145 — Explain deduplicated 0-of-N analysis in run progress modal](../audit/p22/p22-t145.md). **DONE** (2026-12-24; accepted `255cb708f`, integrated `d8c5cc241`). [Archived card](../archive/tasks/p22-t145.md).
146. [P22-T146 — Incremental collection windows and empty-range short-circuit](../audit/p22/p22-t146.md). **DONE** (2026-12-24; accepted `9c734eabb`, integrated `ca396ebb2`). [Archived card](../archive/tasks/p22-t146.md).
147. [P22-T147 — Sources icons/mobile fit, compact Tasks filters & Today/Drawer UI polish](../audit/p22/p22-t147.md). **DONE** (2026-12-24; accepted `1b4149c5d`, integrated `30358bfa6`). [Archived card](../archive/tasks/p22-t147.md).
148. [P22-T148 — Historical schedule admin display coverage](../audit/p22/p22-t148.md). **DONE** (2026-12-24; accepted `ce4e7488`, integrated `c7545886`). [Archived card](../archive/tasks/p22-t148.md).

149. [P22-T149 — Task completion toasts and shared drawer polish](../audit/p22/p22-t149.md). **DONE** (2026-12-25; accepted `67261a63`, merged `6850442e`, [#758](https://github.com/Starck43/social-media-ai/pull/758)). [Archived card](../archive/tasks/p22-t149.md).
150. [P22-T150 — Compact mobile chat and working context](../audit/p22/p22-t150.md). **DONE** (2026-12-25; accepted `6b652f65`, merged `d495ab91`, [#759](https://github.com/Starck43/social-media-ai/pull/759)). [Archived card](../archive/tasks/p22-t150.md).
151. [P22-T151 — First-use task chat hint](../audit/p22/p22-t151.md). **DONE** (2026-12-25; accepted `f9c4557a`, merged `eaadc893`, [#760](https://github.com/Starck43/social-media-ai/pull/760)). [Archived card](../archive/tasks/p22-t151.md).
152. [P22-T152 — Compact mobile chat surfaces](../audit/p22/p22-t152.md). **DONE** (2026-12-25; accepted `ce5d6364`, merged `e1ac610a`, [#761](https://github.com/Starck43/social-media-ai/pull/761)). [Archived card](../archive/tasks/p22-t152.md).

153. [P22-T153 — Task detail tab context and instruction editing](../audit/p22/p22-t153.md). **DONE** (2026-12-25; accepted `63d9bca8`, merged `ceae6580`, [#762](https://github.com/Starck43/social-media-ai/pull/762)). [Archived card](../archive/tasks/p22-t153.md).
154. [P22-T154 — Task notes chronology](../audit/p22/p22-t154.md) — DONE 2026-12-26. Encrypted personal and team notes with desktop and mobile history at `9850faf9f`, migration 0190.
155. [P22-T155 — Platform-neutral search labels and structured source list](../audit/p22/p22-t155.md). **DONE** (2026-12-26; migration 0191, merged `cc8cfa15`, [#765](https://github.com/Starck43/social-media-ai/pull/765)). [Archived card](../archive/tasks/p22-t155.md).
156. [P22-T156 — Shared disclosures, monitoring instructions and task chat](../audit/p22/p22-t156.md). **DONE** (2026-12-25; accepted `1901cd08`, merged `b43f691b`, [#763](https://github.com/Starck43/social-media-ai/pull/763)). [Archived card](../archive/tasks/p22-t156.md).
157. [P22-T157](../audit/p22/p22-t157.md) — DONE 2026-12-26. Retired obsolete schedule readers and verified canonical job settlement at `6121b3d1b`.
158. [P22-T158](../audit/p22/p22-t158.md) — DONE 2026-12-26. Per-platform social collection, entity-only catalog and explicit MAX bot chats at `f2886d324`.
160. [P22-T160 — Task note replies, edits and deletion](../audit/p22/p22-t160.md) — DONE 2026-12-28 MSK, merged via #769 at `df34cf4b`. [Archived card](../archive/tasks/p22-t160.md).
162. [P22-T162](../audit/p22/p22-t162.md) — Platform-aware wizard and collection sidebar, DONE 2026-12-27.
163. [P22-T163](../audit/p22/p22-t163.md) — DONE 2026-12-27. Verified cloud folders and explicit rebinding for document tasks at `19733ba2c`. [Archived card](../archive/tasks/p22-t163.md).
164. [P22-T164](../audit/p22/p22-t164.md) — DONE 2026-12-28. Task grants and account-owner model billing at `6fe3757d3`, migration 0004.
165. [P22-T165](../audit/p22/p22-t165.md) — DONE 2026-12-28. Scheduled search holds, scoped notices and bounded VK recovery at `5c26ce41e`. Migration 0003.
166. [P22-T166](../audit/p22/p22-t166.md) — DONE 2026-12-28. Search budgets, partial coverage and continuation at `98e58f80f`, migration 0005.
167. [P22-T167](../audit/p22/p22-t167.md) — DONE 2026-12-28. VK phrase posts before directory pages and resumable partial results at `815bb9c4c`.

- 2026-12-28 [P22-T168](../audit/p22/p22-t168.md) accepted at `f3bbdb147f1c0c721be849ae8577582954ad12cc`. 17 population tests passed on canonical storage including ownership, rerun and preview checks. External calls were simulated.

- 2026-12-28 [P22-T169](../audit/p22/p22-t169.md) accepted at `f3bbdb147f1c0c721be849ae8577582954ad12cc`. Reproduced six failures. All 52 analysis checks passed with refreshed class contracts and credential masking coverage.

- 2026-12-28 [P22-T170](../audit/p22/p22-t170.md) accepted at `48def911da83a1c025c24187d7b722b202db9d71`. 43 checks passed on Initial including five transferred-command cases, consent, lease loss and delivery. Transport was simulated. Nine private reversal drill variants remain separate and unrun.

- [P22-T171](../audit/p22/p22-t171.md) — DONE 2026-12-28 at `1e2dd18d1`. Private search and managed quota notifications at 80%, 95% and 100%.

- [P22-T172](../audit/p22/p22-t172.md) — DONE 2026-12-28 at `1e2dd18d1`. Weighted managed credits, independent personal usage and picker progress. Migration 0007.

- [P22-T173](../audit/p22/p22-t173.md) — DONE 2026-12-29 at `521b1f5dc`. Personal expiry, incident recovery, replay protection and configurable daily cleanup. Migration 0008.

- [P22-T174](../audit/p22/p22-t174.md) — DONE 2026-12-29 at `607af8b05`. Quiet search settings, bounded page estimates and actionable partial runs.

- [P22-T175](../audit/p22/p22-t175.md) — DONE 2026-12-29 at `c7156b57f`. Responsive settings, a separate tariff tab and unpriced Yandex request usage.

- [P22-T176](../audit/p22/p22-t176.md) — DONE 2026-12-29 at `7ee6123f0`. [P23](p23-task-resources-and-processes.md) resource and process planning.

- [P22-T177](../audit/p22/p22-t177.md) — DONE 2026-12-29 at `5b227f6f6`. [P23 first-wave remote handoff](p23-task-resources-and-processes.md#first-wave-handoff).

- [P22-T178](../audit/p22/p22-t178.md) — DONE 2026-12-29 at `bee16c24c`. [P23 local handoff](p23-task-resources-and-processes.md#second-wave-local-handoff).

- [P22-T181](../tasks/p22-t181.md) — Contact-first correspondence navigation and directory refresh.

- [P22-T182](../tasks/p22-t182.md) — Manual workspace contact and optional unverified local details.
- [P22-T183](../tasks/p22-t183.md) — Workspace-shareable profile links and a single audited decision workflow.
- [P22-T183-F1](../tasks/p22-t183-f1.md) — Preserve private contact provenance and scope all read/write surfaces.
- [P22-T183-F2](../tasks/p22-t183-f2.md) — Explicit grants and reviewed profile linking.
- [P22-T184](../tasks/p22-t184.md) — Contact updates from explicitly scoped canonical tasks.
