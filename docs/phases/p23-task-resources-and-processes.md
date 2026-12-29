# P23 — Task resources and business processes

[Product](../product/DESIGN.md#task-sources-and-destinations) · [Universal tasks](../product/UNIVERSAL_TASKS.md#product-decision) · [Dispatch order and live status](../../ROADMAP.md#execution-queue)

Help a person choose one task or a set of reusable tasks in chat. Let them connect only the resources each step needs. Prove creation, approval and execution before building a visual process editor. Document chains are evidence about transactions and can span unrelated runs.

## Plan

1. [P23-T01](../tasks/p23-t01.md) — Agent suggests one task or a chain.
2. [P23-T02](../tasks/p23-t02.md) — Compatible sources and destinations.
3. [P23-T03](../tasks/p23-t03.md) — Task tabs and contextual sidebar.
4. [P23-T04](../tasks/p23-t04.md) — Scoped folder access and connector dialogs.
5. [P23-T05](../tasks/p23-t05.md) — Task dependencies and previous results.
6. [P23-T06](../tasks/p23-t06.md) — Multi-source execution and provenance.
7. [P23-T07](../tasks/p23-t07.md) — Agent creates linked drafts on approval.
8. [P23-T08](../tasks/p23-t08.md) — Source picker in create and edit.
9. [P23-T09](../tasks/p23-t09.md) — Run prerequisites, decisions and recovery.
10. [P23-T10](../tasks/p23-t10.md) — Document chains from agent evidence.
11. [P23-T11](../tasks/p23-t11.md) — Agent helps connect and launch.
12. [P23-T12](../tasks/p23-t12.md) — Local folder in the task dialog.
13. [P23-T13](../tasks/p23-t13.md) — Cross-service inputs for business tasks.
14. [P23-T14](../tasks/p23-t14.md) — End-to-end task and process journeys.
15. [P23-T15](../tasks/p23-t15.md) — Approved file and business writes.
16. [P23-T16](../tasks/p23-t16.md) — Visual process editor.

## Delivery rules

- Start with advisory tools and instructions. Update them again at the first eligible point for linked drafts and for assisted setup and launch. Other lanes can run concurrently. Use the direct dependencies in ROADMAP. Acceptance of a predecessor means its interface is available in dev. No global wave barrier.
- Claim one card in a dedicated worktree. Use the owned modules and matching tests. If two workers need a shared file, agree on one writer and a tested interface first. T02 owns the catalog, T03 the editor shell, T04 the connector dialog, T08 its task integration. T12 and T13 use separate adapters. T01 → T07 → T11 owns prompt and tool registration. Reserve migrations separately and serialize shared PostgreSQL checks.
- Build on canonical tasks, revision bindings, existing commands, receipts and per-run authorization. Never repurpose related links as execution triggers. Preserve [provider limits](../product/TASK_TYPE_ROLLOUT.md#disposition-of-earlier-work), including P12-T12, Q-19/Q-22 and live activation decisions. A dependency never grants access, spends money or authorizes a provider by itself.
- For UI work apply the [shared controls](../product/UI_STYLE_GUIDE.md#shared-components). Prefer `switch_toggle` for an independent on/off setting such as including subfolders. Use `choice_check` for membership in a selection or explicit acknowledgement, `popover_select` for single choice and buttons for commands. Never use a switch to bypass consent or confirmation. Preserve the current form save model, accessible names, keyboard focus, narrow-screen panels and both themes.
- Each card requires focused positive and negative tests for its acceptance cases, actual registered entry points and independent review. UI changes need desktop and mobile browser evidence. Persistent behavior needs isolated real PostgreSQL checks, with migration and safe reversal evidence where applicable. Mark external fixtures explicitly. Record checks, SHA, limits and rollback in the card. No live activation from this plan.
