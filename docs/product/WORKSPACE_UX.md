# Workspace experience and information architecture

Target design recorded by P20-T01 ([../audit/p20-t01.md](../audit/p20/p20-t01.md)) at the owner's request
(2026-11-05). It is **not shipped**: every change lands through its own task and
acceptance. Current navigation is data in `app/web/nav.py`; shared web control styles
(buttons, compact pills, custom `popover_select` listboxes, circular checkboxes, range
sliders) are defined in [UI_STYLE_GUIDE](UI_STYLE_GUIDE.md); current chat behavior
is in [AGENT](../agent/AGENT.md). Russian strings below are proposed UI labels, except
where owner decisions are recorded below.

## Principles

1. **Four daily entry points.** «Сегодня» answers *what needs me now*; «Чат с
   агентом» lets a user ask, delegate and decide in words; «Переписка» and «Задачи»
   are where correspondence and work items are handled. Monitoring, knowledge,
   CRM/1C and settings are specialist or setup areas reached from these or from
   the sidebar.
2. **Chat is the primary interaction, not the only place.** Contact cards,
   calendar, documents and inbox work without the agent; the agent sits beside
   them through context handoff (P12-T06). Nothing is
   available only through a prompt.
3. **Read each fact from its owner.** Today, Tasks and Calendar project local work,
   authorized upstream items and pending decisions. External issues and events retain
   their source identity and access rules. [Source authority](../audit/q/q-21-source-authority.md)
4. **One decision, one authority.** An approve/reject control anywhere (Today,
   chat card, inbox, document, bot) calls the owning ledger with the exact item;
   no surface keeps its own approval state.
5. **Personal by default, team on demand.** Lists default to «Моё»; «Команда»
   widens them only within the actor's permissions ([TENANCY](../platform/TENANCY.md#roles-and-permissions)).
6. **Honest states.** Unavailable source, partial coverage, low confidence,
   pending, failed and unknown outcomes are shown, never rendered as empty truth.
7. **Progressive disclosure.** Queue, action log, audit, models and operator
   tools sit under «Система» for roles that have them; daily users do not need them.
   A single user can start with a verifiable answer, a reviewable draft or a
   saved personal task. Reusable roles, team memory, additional connectors and
   scheduled exports become options when the work needs them.

The [Task type rollout](TASK_TYPE_ROLLOUT.md) tracks concrete page-to-task journeys
and distinguishes an existing sidebar entry from a verified feature.

## App navigation

The sidebar follows the accepted [P22-T16 layout](../audit/p22/p22-t16.md).

| Group | Items |
| --- | --- |
| Pinned | Сегодня, Задачи |
| Агент | Чат с агентом, Источники, Аналитика, Рассылки, Сценарии |
| Общение | Переписка, Контакты |
| Документация | Документы и версии, База знаний, Файлы, Закупки |

Rules:

- A module adds a sidebar item only for a list of its own objects that people
  open daily. Integrations (mail, messengers, Bitrix24, 1C, calendars, local
  connector, models) are connections in Settings and surface as context and
  sources, not as sidebar items.
- «Задачи» opens the canonical list with `planner.task.view`. The sidebar,
  drawer and bottom bar use the same permission as the list route.
- «Источники» is a daily entry under «Агент» behind `collection.source.view`
  (P22-T102); it opens `/web/sources` in the sidebar and drawer. Choose sources
  in the task wizard. Settings has no Sources tab: old `?tab=sources` bookmarks
  redirect to the gated page, which explains a missing right.
- Pending decisions appear in «Сегодня», as a header badge and in chat; a
  a separate «На согласовании» page handles volume ([P20-T03 acceptance](../audit/p20/p20-t03.md)),
  not as another daily entry point.
- Mobile bar: «Сегодня», «Чат», «Переписка», «Задачи», «Ещё» (drawer). Chat is
  included because it is the primary workspace; decided by the owner on
  2026-11-07 (O-3, see below). P22-T16 updated the correspondence label.
  Keep the bar on those four daily sections. On secondary pages the header
  opens the same drawer, leaving vertical space for the page controls.

## Chat page

| Zone | Contents | Does not contain |
| --- | --- | --- |
| Header | Workspace and role line (existing), boundary badge (which model class will see the next message: cloud/company/local), clear history | Settings forms |
| Left | Global sidebar, collapsible to icons on this page | A second conversation list in v1 |
| Center | Messages and typed inline cards (below) | Full lists of inbox, tasks or calendar |
| Composer | Removable context chips (task, thread, contact, document, case), attachments, quick actions («Подготовить задачу», «Разобрать результат», «Что дальше?») | Hidden context the user cannot see |
| Right panel | Tabbed «Рабочий контекст», collapsible; a drawer below `lg` | Admin tables, global inbox |

**Conversation selection (P22).** Entering `/chat` shows «Основной чат» for the signed-in user in the active workspace. Choosing an authorized task session in the right sidebar swaps the central transcript and composer to that task’s private session in place. Selecting «Основной чат» restores the original history. The task card drawer opens the same task session.

**Inline cards** are rendered from owning services and refresh from them; each
links to its authoritative record: plan preview (run/edit), decision (exact
payload, expiry, approve/reject), progress (phase, cancel), result (summary,
evidence, coverage and limitations), draft (reply or document, opens in its
editor), brief (attention items).

**Right panel tabs** (at most four, state remembered):

1. «Контекст» — the selected object's summary, its own quick actions and «Открыть
   страницу». Extends today's task picker/current task to threads, contacts,
   documents and cases. Settings links («Источники», «Сценарии») move here or to
   empty states.
2. «Ждут решения» — the actor's pending decisions, filtered to the selected
   context when there is one.
3. «В работе» — running and recent agent runs and delegated steps with progress
   and cancel ([../audit/p20-t04.md](../audit/p20/p20-t04.md)).
4. «Материалы» — citations/evidence of the last answer and attachments.

**Chat dock.** «Спросить агента» uses the global conversation with an object context chip and page-specific question suggestions (such as Today priorities, overdue tasks, and unanswered threads). On task cards, the separate «Поручить агенту» link opens a right-hand drawer for that specific task for open work without an attached scenario, subject to workspace AI and task access. Both surfaces render messages and the composer through the same chat component. [P22 conversation contract](UNIVERSAL_TASKS.md#task-conversations)

Planned [source citations](../tasks/p23-t52.md) lead to the authorized excerpt and
show when access is unavailable. Planned [workspace search](../tasks/p23-t55.md)
lets the user choose individual results as removable context before asking a
question. Both flows use current source grants and show their coverage.

## Today page

In a selected space with a verified absence of accessible tasks, sources and local work, authorized creators see one «С чего начать» card instead of empty dashboard panels. Useful unread results and priorities from other readable spaces remain in a separate block. Failed or partial local reads do not establish emptiness. An account-wide expired VK credential is a workspace signal only when an active source in that space is bound to that person's credential; personal settings remain available independently.

In an active space, Today starts with a personal brief, not a workspace switcher. It links open urgent/overdue tasks and recent **unread, individually readable results** across the signed-in user's active web memberships. There is no reliable per-device absence timestamp: the visible window is actual completion in the past 24 hours, with an explicit link for older unread results from 1–30 days. Bounded scans and partial/unavailable coverage are labelled. A home visit or opening a result does not mark it read: «Просмотрено» acknowledges exactly one run for this user. Scheduled completions are included even if the series has since ended. Opening another workspace is a deliberate, reauthorized action; the currently open workspace does not change during projection.

The plan, current/overdue/snoozed lists and decision/reply queues belong to the current workspace. Within a task group, higher priority precedes deadline; due dates follow the workspace’s local day. An ordinary open task can be overdue; a repeating schedule never is. Finished series leave the agenda. The repeat badge displays the latest actual admission status and a next time only when known. Ordinary personal tasks closed today remain in a separate completed list. The round control opens a confirmation for the canonical task (or occurrence), not a dismissal. Personal task snooze/hide is independent of task completion and run read receipts. «Все результаты задачи» opens the standard task-wide results dialog, not a promise to focus one run. «Просмотрено» still applies only to the identified run.

«Поручить агенту» requires an editable open task and a supported runnable saved plan with its current source/payer checks; the link opens the task's chat, not a run. «Перейти в чат» opens the shared dock. Quick questions from Today prefill an editable draft; they never post automatically or copy titles from other workspaces. Connector and delivery issues link to available recovery actions. The brief uses verified data and makes no paid inference on page load.

[Planned priority brief](../tasks/p23-t53.md) adds up to three sourced priorities
within the existing Today presentation. Synthesis can precompute under current
budgets or follow an explicit request. The verified deterministic summary
serves as fallback. The separate cross-workspace unread block keeps its scope
and read state. Draft correction and snooze use the existing item and decision
paths. The final payload is reviewed before approval. Memory is private by
default, with an explicit team scope for users permitted to manage it.

**Attention item projection** (read-time, no copy): provider and kind,
authoritative reference and route, redacted title, reason, recommended priority
with its basis, due/expiry, owner-reported state, allowed actions (links to the
owner's actions), data boundary and freshness. Message bodies are never copied
([D11](../audit/q/q-19-messaging-decisions.md)). Each module contributes a provider
when its own task lands; [P20-T02](../audit/p20/p20-t02.md) defines the contract with
social results as the first provider.

## Correspondence

In P22, «Переписка» starts with all correspondence accounts the user connected in Settings
and can read in this workspace. Users can open this view directly without creating a task.
Finding a sender opens their history across mailboxes, messengers
and social inboxes. Each message identifies its account and original thread. Account, channel
and date filters narrow that view. A connection requiring sign-in appears in coverage while
available messages from the other accounts remain visible. [Sender identity and coverage](../archive/tasks/p22-t10.md)

Each inbox needs its own correspondence read grant. For example, reading public VK posts gives
no access to private VK messages. The earlier mail and messenger paths are P15-T01 and P15-T02.
Ingest metadata → thread → triage («Нужен ответ», «К сведению»,
«Подождёт», «Не уверен» with a reason) → the agent proposes a reply draft, a
planner task, a follow-up, a document or a CRM note → the user edits and approves
→ outbox ([../audit/p15-t05-0141.md](../audit/p15/p15-t05-0141.md)) and senders ([P15-T06](../audit/p15/p15-t06.md))
→ delivery status in the same thread. The agent never sends without the owning
approval; notifying a workspace user never uses the outbox (D19).

## Tasks as the universal tool

In [P22](UNIVERSAL_TASKS.md), a title is enough to save a task. The same card can gain
people, a deadline or automated steps later. The editor asks only for fields relevant
to earlier choices and supports Back. Detail shows Run now for runnable tasks,
Accept/Reject for eligible reviewers, and a confirmation before deletion.

[Planned plain-language setup](../tasks/p23-t54.md) starts with the requested
business result and lets the user preview automation when it is useful. Show
the trigger, source access, expected result and approval before saving. Saving,
starting a run and approving an external write are distinct actions.

A commitment from correspondence or a document becomes a task with a deadline, source
citation and reminder after approval. It appears in «Задачи» and the task calendar.
Authorized `/followups` bookmarks redirect to the filtered task list. [P22-T15](../archive/tasks/p22-t15.md) · [P22-T12](../audit/p22/p22-t12.md)

The [P20 hub](../audit/p20/p20-t10.md) remains the compatibility baseline for planner
and agent links, calendar views and confirmed application of run results.

## Team work

A workspace is the team space. Assignee, watchers and the «Моё / Команда» switch
use existing roles. The Tasks hub lists the workspace's own canonical tasks and
does not read tasks from external services. Bitrix24 stays the CRM/messaging
connector and is planned for client cards, not as a task source. Mentions and
reminders use the one notification surface (D18).

Team use grows from the same daily flows. An actor explicitly assigns or shares
an eligible item within workspace permissions. Private drafts, memory and
source credentials stay private. A configured [specialist role](../tasks/p23-t57.md)
keeps its identity and source policy when used on a task or in chat. The owning
decision records the approved draft and its edits.

## Documents, CRM and 1C

These open as context from a contact, case, thread or task; the agent works on
them through context chips. Writes use their existing previews and approvals
([P13-T04](../audit/p13/p13-t04-p14-t04-business-crm.md), [P17-T04](../audit/p17/p17-t04.md),
[../audit/p19-t04.md](../audit/p19/p19-t04.md)).

For [new business connectors](../tasks/p23-t56.md), start with the read needed
for the current job. Show the active service, granted tools and recovery link.
An authorized configuration and exact-payload approval are required for writes.

## Surface parity

Every user capability is one permission-checked service behind several surfaces.

| Surface | Required for | Notes |
| --- | --- | --- |
| Web page | Every end-user capability | Primary visual surface |
| Chat tool (web, Telegram, MAX) | Reads, previews and drafts an agent can usefully perform | Writes stop at the owning preview/approval |
| API `/api/v1` | Every web capability | Typed schemas, generated route tables |
| CLI | Operator, bulk, automation and every recovery operation | Same services, dry-run where the service has one |
| Admin | Operator configuration and inspection | Not an end-user workflow |
| Bot decision buttons | Later task | Until then the bot links to the web decision |
| Desktop | Future | See [PLATFORM_TOPOLOGY](PLATFORM_TOPOLOGY.md#access-clients) |

## Owner decisions and open questions

Source: [owner answers](https://app.notion.com/chat?t=40fa7457748980d094a100a930619250).

- **O-1 decided:** one «Задачи» section with «Мои дела», «Поручения агенту» and «Календарь». Coordinate with the active P16-T01 owner.
- **O-2 superseded (owner, 2026-12-06):** «Сегодня» is always the start page; the settings start-page picker was removed in [P22-T43](../audit/p22/p22-t43.md) and `/` always renders «Сегодня».
- **O-3 decided (owner, 2026-11-07):** the mobile bar is «Сегодня», «Чат», «Входящие» (when permitted and ready), «Задачи», «Ещё» — exactly as proposed above.
- **O-4 decided in principle:** users choose their own task service. The first supported connector and rollout order remain open; no universal provider mandated.
- **O-5 updated (Q-28):** Keyless Exa is available to authorized public-search users. Yandex is the default when enabled for the superuser or explicitly shared by that superuser with the workspace. Its daily request limit is shared across chat and tasks. A pinned task keeps its provider. Test-only plans remain offline.
- **O-6 decided (owner, 2026-11-11):** enable a bounded public-web research step in the delegated task workflow. This resolves the P20-T12 ↔ P20-T04 circular gate: [P20-T12](../audit/p20/p20-t12.md) delivers an agent-task web-research step, while accepted [P20-T04](../audit/p20/p20-t04.md) refuses such steps until P20-T12 is accepted. Bounds stay as scoped there: public pages only, no login, form submission or CAPTCHA handling, the O-5 stub remains clearly marked and is never presented as live evidence, no paid provider activation and no new spend. The step is admitted only when the web-research capability is available and under the existing delegation caps. The accepted v1 workflow keeps rejecting the step; the capability ships as the next workflow version, so pinning callers to v1 remains the rollback.
