# Task kinds, sources and built-in operations

[Task storage and retirement contract](TASK_AUTOMATION.md#target-storage). Build new features on canonical tasks, revision bindings and runs. Keep system schedules and delivery settings separate. Do not introduce AgentTask dependencies.

[Universal task contract](UNIVERSAL_TASKS.md) · [Workspace UX](WORKSPACE_UX.md) · [P22 implementation cards](../phases/p22-universal-tasks.md#non-social-task-kinds)

## Product rule

The user picks a kind of work and a result. The application shows only compatible
sources and supported operations. A connector declares the task kinds, typed
resources and operations it can serve; one connector may serve several kinds.
Discovery for configured providers is separate from selecting a resource.
A connection identifies an account and grants, a resource identifies what is
read, and the task binding is an explicit choice of that resource or a bounded
discovery path. Enforce the same actor, workspace and account checks in service
commands, not just in the picker. Recheck access for each run and when reading
evidence. Web, CLI, API and agent tools share those commands.

A scenario is optional. Routine operations work from the relevant page or from
a task using built-in, typed operations and sensible output defaults. A scenario
revision can customize analysis, prompt or output, but cannot grant permissions,
activate a provider, switch the payer or authorize external delivery. Keep
original/source provenance and admitted plan revisions with result references.

## Selecting resources across services

Target behavior for creation and later edits, subject to the operation catalog and [file capability gates](../tasks/p12-t12.md).

1. In «Мои подключения», the user selects accounts and permitted folders, including the local folder on this device. Default to reading. Offer write access separately only where supported. A grant bounds what the user can choose in a task. It never adds a folder to every task or exposes it directly to another service.
2. The operation determines compatible inputs and destinations. For example, a Bitrix24 deal review may also need a contract folder. A contact count needs no disk controls. Adding a second folder later keeps the first selection intact. Bind each resource explicitly and distinguish reading, model disclosure, writing and external delivery.
3. In the editor’s right panel show selected resources first, then compatible connections. Reuse the settings connector dialogs and shared custom controls in place. Omit a separate settings link and global disk actions. Use the system picker for local permission. Preserve the draft on return or cancellation.
4. Save incomplete drafts. If a required resource is missing, block execution and offer the precise remedy. An agent may explain the need, prepare a selection and open the dialog. The authorized user chooses the scope and confirms access. Recheck at execution and before each effect. Pause interrupted browser work with its checkpoint and surface recovery in the task, notifications and dashboard.
5. In the future «Документы» view, group evidence actually used in agent results by business transaction. Link each item to its source, version where known, task and run. Preserve distinct revisions, flag uncertain matches and recheck viewer access. A folder connection alone contributes no rows.

## What is already on dev

| Area | Present (not a live-activation claim) | Rollout |
| --- | --- | --- |
| Social monitoring | Canonical collection and results, including platform search and typed scenario flow. Preserve behavior; VK global search is not public Internet search. | [T86](../audit/p22/p22-t86.md) compatibility only |
| Web research | Global Web Search is an explicit task source, separate from social search. The existing runner uses the selected provider subject to policy; stub-pinned plans stay stubbed. The default `brief_v1` separates the answer, cited evidence and uncertainty. | [T87](../audit/p22/p22-t87.md) provider boundary → [T88](../audit/p22/p22-t88.md) typed task journey |
| Correspondence and contacts | The bounded T89 intake accepts IMAP headers and Telegram journal metadata from explicitly selected, authorized accounts through injected readers; there are no default live readers in that intake. T90's contact timeline preserves account/thread provenance across pages, with a manual task follow-up that saves without launching or sending. | [T89](../audit/p22/p22-t89.md) source intake → [T90](../audit/p22/p22-t90.md) unified contact timeline |
| Documents, files and knowledge | Existing document versions and diff tools, file workspace and knowledge surfaces with distinct byte/permission gates; default-off Files nav suppressed with honest source-type availability. | [T91](../audit/p22/p22-t91.md) accepted inline draft operations; [T92](../audit/p22/p22-t92.md) accepted page/task/API/CLI/agent entry points |
| Planner, calendar and external work/CRM | Existing planner and provider-specific contracts, not uniform resource selection. Some read paths are fixtures or separately gated. | [T93](../audit/p22/p22-t93.md) accepted typed read resources |
| Remaining menu and media | Sidebar exposes Today, Analytics, Digests, Scenarios and Cases; route presence does not imply the complete agent journey. The accepted `media.generate_image_draft` typed seam and page draft use an offline fixture adapter for encrypted, owner-scoped artifacts. This does not establish worker or agent-toolset integration, live generation, upload or publication; having a vision model does not establish image generation. | [T94](../audit/p22/p22-t94.md) Cases and route audit; [T95](../audit/p22/p22-t95.md) image drafts |

## Disposition of earlier work

| Earlier work | Decision |
| --- | --- |
| [P15-T01–T04](../audit/p15/p15-stack.md), [T08](../audit/p15/p15-t08.md), [T09](../audit/p16/p16-t01-p15-t09.md) | Reuse the accepted inbox, IMAP, identity and permissions. T89 added bounded metadata intake with access checks at selection and replay; T90 added the combined contact timeline. Approved reply and provider writes remain separate. |
| [P19 document plan](../phases/p19-document-management.md#plan) | Reuse revision history, diff, restore, revision-bound approvals and metadata search. T91/T92 cover new operations and access to them, not document-body indexing or reimplementation of accepted features. |
| [P16 planner plan](../phases/p16-planner-calendar.md#plan), [P22-T85](../audit/p22/p22-t85.md) | Reuse the planner and calendar read contracts in T93. Keep the T85 evidence and holds. New connectors do not authorize a freeze or replay. |
| [P12-T12](../tasks/p12-t12.md), [P8-T34](../audit/p8/p8-t34.md), [Q-19](../tasks/q-19.md), [Q-22](../tasks/q-22.md) | Keep separate for exact bytes, activation, real-device and native-platform evidence. T91/T92 can ship on already permitted inputs without waiting on those gates. No remote write or new byte authority. |
| [P22-T84](../tasks/p22-t84.md), [P20-T05](../tasks/p20-t05.md) | Keep the owner's live VK and browser deferrals, without making either a prerequisite for the fixture-backed contact and public HTTP journeys. |
| [P14-T08](../tasks/p14-t08.md), [Jira/Slack live caveat](../audit/p22/p22-t13.md#residual-note-recorded-as-a-tracked-caveat), [CRM R3-live caveat](../audit/p22/p22-t75-r3-mock.md#tracked-caveats-resume-owners-r3-live-gate) | Do not merge on-premise setup, real-provider validation or upstream writes into T93. It owns supported read selection only. |

## Delivery and release boundaries

1. Start the typed provider compatibility projection and provider-ready public
   discovery on disjoint paths. Baseline document operations can run in a
   separate lane. Integrate task/editor paths only after their predecessor
   contracts are accepted. Run the existing social workflow as a regression.
2. Use real owning services in isolated test workspaces. Replace external
   network/model endpoints with explicit fixtures unless there is separately
   approved live evidence; test partial coverage, revoked access, denial, and
   the same selected resource and result across the four surfaces.
3. No new spend or live searches under [O-5](WORKSPACE_UX.md#owner-decisions-and-open-questions),
   no deferred browser pilot, no live personal VK history under
   [P22-T84](../tasks/p22-t84.md), and no reopening the
   [file byte/activation gates](../tasks/p12-t12.md#residual-slices-unblock-or-owner-prioritize-first).
   The [CRM live transition gate](../archive/tasks/p22-t75.md) and
   [Jira/Slack live verification](../audit/p22/p22-t13.md) are not satisfied by this plan.
   No live provider credentials, external messages, production deployment
   or public database changes are part of these cards by default.

When a card closes, update this plan’s links to the accepted audit or archived
card; status otherwise lives only in [ROADMAP](../../ROADMAP.md).
