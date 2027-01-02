# P23 — Task resources and business processes

[Product](../product/DESIGN.md#task-sources-and-destinations) · [Universal tasks](../product/UNIVERSAL_TASKS.md#product-decision) · [Dispatch order and live status](../../ROADMAP.md#execution-queue)

Help a person choose one task or a set of reusable tasks in chat. Let them connect only the resources each step needs. Prove creation, approval and execution before building a visual process editor. Document chains are evidence about transactions and can span unrelated runs.

## Plan

1. [P23-T01](../audit/p23/p23-t01.md) — DONE 2026-12-29. Chat advice and explicit launch consent (0b3ec3e77).
2. [P23-T02](../audit/p23/p23-t02.md) — DONE 2026-12-29. Compatible resource selection and execution checks (1de6664ed).
3. [P23-T03](../audit/p23/p23-t03.md) — DONE 2026-12-29. Task tabs, scoped search and draft protection (f45960619).
4. [P23-T04](../audit/p23/p23-t04.md) — DONE 2026-12-29. Scoped device and Yandex folder selection with a trusted task caller (02de867b5).
5. [P23-T05](../audit/p23/p23-t05.md) — DONE 2026-12-29. Task dependencies, branch decisions and authorized result references (cd161169d).
6. [P23-T06](../audit/p23/p23-t06.md) — DONE 2026-12-29. Multi-source execution, safe resumption and authorized provenance (bea2ff971).
7. [P23-T07](../audit/p23/p23-t07.md) — DONE 2026-12-29. Confirmed linked drafts in both web chats (9e51225fe).
8. [P23-T08](../audit/p23/p23-t08.md) — DONE 2026-12-30. Shared task folder picker and recovery (4af886dec).
9. [P23-T09](../audit/p23/p23-t09.md) — DONE 2026-12-30. Explicit activation, dependency checks and one-shot recovery (0de6329d7).
10. [P23-T10](../audit/p23/p23-t10.md) — DONE 2026-12-30. Document chains from agent evidence (8f9a0cc49).
11. [P23-T11](../audit/p23/p23-t11.md) — DONE 2026-12-30. Assisted launch with locked confirmation and resource recovery. (a9c40e25c).
12. [P23-T12](../audit/p23/p23-t12.md) — DONE 2026-12-30. Scoped local scans in the shared dialog with lease recovery and local cleanup. (b59889af7).
13. [P23-T13](../audit/p23/p23-t13.md) — DONE 2026-12-30. Explicit service inputs and authorized same-run deals and file metadata. (9d1be1425).
   - [P23-T09-F1](../audit/p23/p23-t09-f1.md) — DONE 2026-12-30. Isolated historical 0160 regression. (c9672f793).
   - [P23-T10-F1](../audit/p23/p23-t10-f1.md) — DONE 2026-12-30. Verified disk state and bounded Documents notice. (d40b79a92).
14. [P23-T14](../audit/p23/p23-t14.md) — DONE 2026-12-30. Single-task and linked journeys through chat, resource selection and recovery. (1e992816b).
15. [P23-T15](../audit/p23/p23-t15.md) — DONE 2026-12-30. Confirmed Yandex text creation service only (87a954394). UI and activation pending.
16. [P23-T16](../audit/p23/p23-t16.md) — DONE 2026-12-30. Visual dependency editor, chat revisions and authorized recovery. (25a66b227).
17. [P23-T17](../audit/p23/p23-t17.md) — DONE 2026-12-30. Google localhost, folder selection and disconnection, shared logo (56b6d045c).
18. [P23-T18](../audit/p23/p23-t18.md) — DONE 2026-12-30. Safe provider-account binding and portrait editor, PG16 (4/4); integrated `bb0431cf`.
19. [P23-T19](../audit/p23/p23-t19.md) — DONE 2026-12-30. Isolated Yandex competing creation preserved the first file (50e049556).
20. [P23-T20](../audit/p23/p23-t20.md) — DONE 2026-12-30. Encrypted read-only Yandex Disk grant renewal and a separate folder selection deadline (989097f3d).
21. [P23-T21](../audit/p23/p23-t21.md) — DONE 2026-12-30. Isolated Yandex Disk device grants, safe consent recovery and callback log privacy (387975e6d).
22. [P23-T22](../audit/p23/p23-t22.md) — DONE 2026-12-30. Shared cloud folder screens, per-folder Disk access and service disconnect, and VK OAuth with personal revocation (c62809987).
23. [P23-T23](../audit/p23/p23-t23.md) — DONE 2026-12-30. Separate per-folder Disk write consent (013a435d0).
24. [P23-T24](../audit/p23/p23-t24.md) — DONE 2026-12-30. Unified connector dialog regression checks (c6907b507).

25. [P23-T25](../audit/p23/p23-t25.md) — DONE 2026-12-30. Yandex Disk file confirmation UI (afab0025d). Live activation pending.

26. [P23-T26](../audit/p23/p23-t26.md) — DONE 2026-12-31. Yandex ID profile import on registration, explicit link and sign-in (5be186a7d).

- [P23-T28](../audit/p23/p23-t28.md) — DONE 2026-12-31. Automatic social portraits and same-account link confirmation (59701e2df).
- [P23-T29](../audit/p23/p23-t29.md) — DONE 2026-12-31. Google and Yandex ID buttons with isolated SDK hosting and OAuth fallback (bcea2e810).
- [P23-T30](../audit/p23/p23-t30.md) — DONE 2026-12-31. Hide unconfigured connectors and retain saved-account management (af6a94b00).
- [P23-T32](../audit/p23/p23-t32.md) — DONE 2026-12-31. Compact Mail and Calendar dialogs and in-place provider return (41c00886e).
- [P23-T27](../audit/p23/p23-t27.md) — DONE 2026-12-31. Dedicated Yandex Mail and Calendar OAuth clients (498cf980b).
- [P23-T34](../audit/p23/p23-t34.md) — DONE 2026-12-31. Yandex Calendar connection and use in planning (498cf980b).
- [P23-T31](../audit/p23/p23-t31.md) — DONE 2026-12-31. Confirmed Yandex event creation for timed tasks (498cf980b).
- [P23-T33](../audit/p23/p23-t33.md) — DONE 2026-12-31. Read-only collection of OAuth mailbox headers (498cf980b).

- [P23-T35](../audit/p23/p23-t35.md) — DONE 2026-12-31. Owner-only Google identity and configurable service visibility, local 0019 (48446af77).
- [P23-T36](../audit/p23/p23-t36.md) — DONE 2026-12-31. Single-event Yandex Calendar edit and delete adapter (dd4aa02a9).
- [P23-T37](../audit/p23/p23-t37.md) — DONE 2026-12-31. Task event edit and delete integration (24092a094). Live activation tracked separately.
- [P23-T38](../audit/p23/p23-t38.md) — DONE 2027-01-01. Retry empty Yandex calendar discovery and center OAuth windows (f050c7aa8).
- [P23-T39](../audit/p23/p23-t39.md) — DONE 2027-01-02. Inline calendar choice and one-off creation consent (5792ea798).
- [P23-T40](../audit/p23/p23-t40.md) — DONE 2027-01-02. Compact Yandex connector controls and scoped calendar access (f2f86a7a0).
- [P23-T41](../audit/p23/p23-t41.md) — DONE 2027-01-02. Gmail confirmation and Google calendar management, migration 0020 (43dec1c79).
- [P23-T42](../audit/p23/p23-t42.md) — DONE 2027-01-02. Consistent connector states, VK actions, compact saved rows, mailbox and read-only local folder controls (495a214cb). Real-browser/provider follow-up tracked separately.
- [P23-T43](../audit/p23/p23-t43.md) — DONE 2027-01-02. In-dialog Google calendar selection (ee4a21270).
- [P23-T44](../audit/p23/p23-t44.md) — DONE 2027-01-02. Connected folder trees and local drive controls (17efe4422).
- [P23-T45](../audit/p23/p23-t45.md) — DONE 2027-01-02. Google Drive OAuth and folder selection (2d29ef9e1).
- [P23-T46](../audit/p23/p23-t46.md) — DONE 2027-01-02. Google Drive folder access and text files (722bdd574).
- [P23-T48](../audit/p23/p23-t48.md) — DONE 2027-01-02. Compact Google and Yandex picker for individually selected folders; isolated PG persistence and revocation accepted (ca36e4293). Whole-disk access and live-provider checks tracked separately.
- [P23-T47](../audit/p23/p23-t47.md) — DONE 2027-01-02. Yandex Disk folder selection with existing authorization (8c611169b).
- [P23-T49](../audit/p23/p23-t49.md) — DONE 2027-01-02. Scoped Google Drive task listing, explicit read and confirmed creation (6a4a2ab15c39d2b84bfb9d80c24d0b0fda028cc7).
- [P23-T50](../audit/p23/p23-t50.md) — DONE 2027-01-02. Google and Yandex calendar task creation, sync and planner projection verified with synthetic providers on PostgreSQL (3b111e024a24d4302fe913f6c7118b9e6de4ae40).
- [P23-T51](../audit/p23/p23-t51.md) — DONE 2027-01-02. Verified two Yandex roots, provenance, revocation and Drive results (e7e45b3ae769641c37050104a827abab626d2a60).
- [P23-T52](../tasks/p23-t52.md) — Verify answers and digests with source citations.
- [P23-T53](../tasks/p23-t53.md) — Review today's priorities, drafts and personal memory.
- [P23-T54](../tasks/p23-t54.md) — Describe a task and preview its automation.
- [P23-T55](../tasks/p23-t55.md) — Find business records and choose agent context.
- [P23-T56](../tasks/p23-t56.md) — Connect business systems for scoped reads and approved writes.
- [P23-T57](../tasks/p23-t57.md) — Reuse specialist roles and review draft changes.
- [P23-T58](../audit/p23/p23-t58.md) — DONE 2027-01-02. Reviewed the competitor comparison and refined the solo workflow, pilot and explicit team handoff across T52–T57 (b014ee4f22c06739f31085d059da6fa6d2cce238).

### Everyday business work

P0 (T52–T54) starts with one person's work: verify an answer, choose today's next action, and turn a request into a saved task or automation preview. P1 (T55–T56) makes it easier to find records and connect a specific service when the work needs it. P2 (T57) adds reusable specialist roles and a reviewable diff to the same approval flow. Solo use starts with existing permissions and the default agent. Team access uses explicit assignment or sharing through the same tasks, grants and approval records.

Use one supplier-quote pilot across these cards. Give a business owner the same messages, versions and permissions in the current and proposed flows. Ask them to confirm the latest delivery date, prepare a reply and save a follow-up. Record elapsed time, source switches, wrong-version choices, unverified claims and whether they understand the approval before confirming it. Repeat with one expired source. After one week, check whether the owner returns for another quote and can repeat the flow unaided.

Count the pilot as successful if the owner reaches a verified result faster or in fewer steps, with at least the same accuracy, clear approval and repeat use after a week. Pause expansion if source access or approval safety fails, recovery is unclear or the owner cannot repeat the flow. When synthesis or a connector is unavailable, keep the deterministic Today summary and the manual title-only task path available to an authorized creator without paid inference. Client measurements are pending.

Keep T52 draft PR review and its acceptance separate from the T53 and T54 approved mockups. T55–T57 still require owner approval of their interactive mockups before implementation. See the cards for required evidence and recovery checks.

## First wave handoff

Each first-wave card is independently deliverable on current dev. Read its scope and the [delivery rules](#delivery-rules). No access to the planning chat or sibling branches is needed. T01 uses existing reads, T02 keeps existing consumers compatible, T03 uses existing card data. Do not depend on unmerged sibling branches. Each first-wave change must work on its own, including when a sibling has already landed. Document any shared-file conflict before expanding scope.

For a remote assignment, use [remote-task](../../.agents/skills/remote-task/SKILL.md) with one ID. Fetch fresh origin/dev, check open PRs and publish only your registry claim before editing. Open one Draft PR to dev with the first useful branch edit. Keep scope and acceptance in the card, evidence in the PR body and code-specific questions in review comments. Record the base and tested commits, files read, results, remaining gaps and rollback. Coordinate any enduring scope decision back into the card.

### Verification split

- Read [test conventions](../../tests/AGENTS.md). For the remote suite, replace `<paths>` with the exact DB-free files in your card, including the new tests you write. Run `PYTHONPATH=.:tests python -m pytest --noconftest -p no:cacheprovider -o addopts='' -q --tb=short --no-header <paths>`. Record a failing regression on the baseline and a pass on the candidate. Use the real implementation and isolate only external boundaries. Browser tests require working Playwright and Chromium. Record skips explicitly.
- Put the local command, scenarios and exact head under **Deferred scenarios** in the Draft PR. The local runner follows the [DB procedure](../process/COLLABORATION.md#database) with the root conftest, verified test_schema and exclusive access. Record dev/branch/schema alignment first. Snapshot schema inventory before the run, use synthetic fixtures, clean up and compare inventory afterwards. Never reset or stamp around a baseline mismatch.
- Keep the claim in progress and PR Draft until required evidence passes on the reviewed code. Do not count missing browser, provider or DB checks as successful. No self-acceptance.

## Second wave local handoff

Start with `$orchestrator-task P23-T04 implement` or substitute T05 or T06. No previous chat required.

1. Fetch origin. Read the requested row and card on origin/dev. Check the phase links and accepted code for each prerequisite. T04 and T06 require T02. T05 requires T01 and T02. A plan, open PR or missing row alone proves nothing. If a dependency is missing, report its ID and stop before claiming the dependent work.
2. For an existing claim, verify owner, branch, worktree, last pushed or local SHA and remaining checks before resuming. Otherwise follow [claim rules](../process/COLLABORATION.md#tasks). Record the current base and prerequisite revisions. Starting points were checked at `f5dcabab8`. Reconcile any changes against current dev before editing. Do not hard-code a future API from these examples.
3. T04 owns folder settings, T05 dependency storage and resolution, T06 execution within a run. Work can overlap once individual prerequisites land. T05 must work with existing authorized results without waiting for T06. Neither requires new folder settings. Keep shared interfaces compatible and coordinate any additional owned paths before editing them.
4. Run the card's focused commands after adding the listed P23 tests. Follow [test rules](../../tests/AGENTS.md) and [database safeguards](../process/COLLABORATION.md#database). Serialize DB work. Verify the actual target, exclusive access and dev, candidate and test_schema revisions. Stop on an unrelated baseline. Before DB changes run `python scripts/ci/schema_inventory.py test_schema "$before"` with a fresh private snapshot path. After every run restore the agreed baseline, remove per-run fixtures, verify retained data and run `python scripts/ci/schema_inventory.py test_schema --diff "$before"`.
5. For migrations use [integration-order numbering](../process/COLLABORATION.md#migration-numbering-and-parallel-tasks). T05 reversal exception: use a disposable isolated database for the destructive or refused-with-data downgrade drill to protect shared fixtures. Record actual baseline, candidate head, upgrade and reversal results, disposal and unchanged shared inventory. No public apply from this plan.
6. Record the tested SHA, commands, results, actual reads, cleanup, limitations and next step in the card. Incomplete checks stay explicit. Hand the exact revision to independent review. On interruption leave a resume branch and the next concrete command.

## Delivery rules

- Start with advisory tools and instructions. Update them again at the first eligible point for linked drafts and for assisted setup and launch. Other lanes can run concurrently. Use the direct dependencies in ROADMAP. Acceptance of a predecessor means its interface is available in dev. No global wave barrier.
- Claim one card in a dedicated worktree. Use the owned modules and matching tests. If two workers need a shared file, agree on one writer and a tested interface first. T02 owns the catalog, T03 the editor shell, T04 the connector dialog, T08 its task integration. T12 and T13 use separate adapters. T01 → T07 → T11 owns prompt and tool registration. Keep migration placeholders distinct, assign numbers only at integration and serialize shared PostgreSQL checks.
- Build on canonical tasks, revision bindings, existing commands, receipts and per-run authorization. Never repurpose related links as execution triggers. Preserve [provider limits](../product/TASK_TYPE_ROLLOUT.md#disposition-of-earlier-work), including P12-T12, Q-19/Q-22 and live activation decisions. A dependency never grants access, spends money or authorizes a provider by itself.
- For UI work apply the [shared controls](../product/UI_STYLE_GUIDE.md#shared-components). Prefer `switch_toggle` for an independent on/off setting such as including subfolders. Use `choice_check` for membership in a selection or explicit acknowledgement, `popover_select` for single choice and buttons for commands. Never use a switch to bypass consent or confirmation. Preserve the current form save model, accessible names, keyboard focus, narrow-screen panels and both themes.
- Each card requires focused positive and negative tests for its acceptance cases, actual registered entry points and independent review. UI changes need desktop and mobile browser evidence. Persistent behavior needs isolated real PostgreSQL checks, with migration and safe reversal evidence where applicable. Mark external fixtures explicitly. For remote work, keep the full check record, limits and rollback in the PR body. Put the tested SHA, short outcome and PR link in the card. For local work record the evidence in the card. No live activation from this plan.
