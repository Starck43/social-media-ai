# Active queue

Read one row with `rg '^- \[P22-T98\]' ROADMAP.md`, then open its card.
[Claim and status rules](docs/process/COLLABORATION.md#tasks) · [Phases](docs/phases/README.md).
Review READY first. Claim the first unassigned TODO with all gates met.
Skip gated work. Only the owner resumes DEFERRED. A dash means no recorded dialogue.

## Priority and complexity

P0 blockers → P1 pilot → P2 hardening → P3 demand-led. Within each band follow row order.
Remaining effort ranges from C1 (isolated) through C2 (bounded), C3 (integration),
C4 (cross-system) to C5 (split and verify in stages).

## Execution queue

### Priority P0

- [P23-T52](docs/tasks/p23-t52.md) Clickable inline source citations in agent chat and digests — **IN_PROGRESS** · Starck43 / AI Studio · `UI/UX mockup review 2027-01-01` · `P0` · `C3`
- [P23-T53](docs/tasks/p23-t53.md) Proactive morning brief on Today dashboard and editable workspace memory — **IN_PROGRESS** · Starck43 / AI Studio · `UI/UX mockup review 2027-01-01` · `P0` · `C4`
- [P23-T54](docs/tasks/p23-t54.md) Natural-language scenario builder with step preview and role templates — **IN_PROGRESS** · Starck43 / AI Studio · `UI/UX mockup review 2027-01-01` · `P0` · `C4`

### Priority P1

- [P23-T58](docs/tasks/p23-t58.md) Prioritize everyday business tasks for solo users and future teams — **IN_PROGRESS** · Codex · [dialogue](codex://threads/01a2d3d3-2023-7851-920b-39a4a332acb7) · `P1` · `C2`





- [P23-T55](docs/tasks/p23-t55.md) Unified Cmd+K cross-source search across channels, disks, 1C, and local folders — **IN_PROGRESS** · Starck43 / AI Studio · `UI/UX mockup review 2027-01-01` · `P1` · `C4`
- [P23-T56](docs/tasks/p23-t56.md) MCP servers, webhook connectors with HITL/read-only controls, and Bitrix24 / amoCRM — **IN_PROGRESS** · Starck43 / AI Studio · `UI/UX mockup review 2027-01-01` · `P1` · `C4`




- [P4-T01](docs/tasks/p4-t01.md) Operator recovery without duplicate delivery on authorized staging — **BLOCKED** · unassigned · — · `P1` · `C3`
- [P6-T01](docs/tasks/p6-t01.md) Retention rollout after separate cutoff, impact and restore review — **BLOCKED** · product-owner · — · `P1` · `C3`
- [P7-T02](docs/tasks/p7-t02.md) One authorized staging operations proof, not a local rehearsal — **BLOCKED** · unassigned · — · `P1` · `C4`

### Priority P2

- [P22-T185](docs/tasks/p22-t185.md) Reconcile retained schedules in shared test_schema — **IN_PROGRESS** · Codex / Astra · [dialogue](codex://threads/01a2c61b-8041-7d41-b335-2575f8217f08) · `P2` · `C3`
- [P23-T57](docs/tasks/p23-t57.md) Role-based workspace sub-agents (@mentions with BYOK model binding) and inline HITL editing — **IN_PROGRESS** · Starck43 / AI Studio · `UI/UX mockup review 2027-01-01` · `P2` · `C3`
- [P2-T09](docs/tasks/p2-t09.md) Verify billing after production activation — **TODO** · unassigned · — · `P2` · `C4`
- [P12-T12](docs/tasks/p12-t12.md) Files pending activation, provider proof or consumer request — **IN_PROGRESS** · Codex · [dialogue](codex://threads/01a2c61b-8041-7d41-b335-2575f8217f08) · [S4](https://github.com/Starck43/social-media-ai/pull/524) · `P2` · `C5`

## Deferred by explicit owner decision

- [P22-T84](docs/tasks/p22-t84.md) Personal VK history after method access and fresh owner consent — **DEFERRED** · product-owner · `codex resume 01a2707e-70bb-77a2-9f98-ce6147e0bad5` · `P2` · `C3`
- [P2-T08](docs/tasks/p2-t08.md) Corporate payer accounts: owner must choose a bounded scope — **DEFERRED** · product-owner · `codex resume 01a17835-5608-7112-9a99-af8b09ba405c` · `P3` · `C4`
- [Q-12](docs/tasks/q-12.md) Account recovery: confirm email before opening self-service — **DEFERRED** · product-owner · — · `P3` · `C4`
- [P14-T08](docs/tasks/p14-t08.md) On-premise Bitrix24 form: customer demand and shared-control recheck — **DEFERRED** · unassigned · — · `P2` · `C3`
- [P20-T05](docs/tasks/p20-t05.md) Browser pilot after proven API and fetch gap plus cost approval — **DEFERRED** · unassigned · [request](https://app.notion.com/chat?t=40fa7457748980d094a100a930619250) · `P3` · `C5`

## Questions


### Priority P2


### Priority P3

- [Q-19](docs/tasks/q-19.md) Native connector recheck and real-device evidence before activation — **IN_PROGRESS** · Codex · [dialogue](codex://threads/01a27fd0-4523-7e21-9707-7323a94da95a) · `P3` · `C4`
- [Q-22](docs/tasks/q-22.md) Native packaging and Windows runtime evidence at project end — **TODO** · owner · [decision](https://github.com/Starck43/social-media-ai/pull/489#issuecomment-6892856024) · `P3` · `C4`

## Accepted with reservations — tracked caveats

[Claim separately](docs/process/COLLABORATION.md#acceptance) before resuming. Remove only when resolved or tracked by an open item.

### Maintenance and coverage

* [P23-T42](docs/audit/p23/p23-t42.md#reservations) — Fix stale T112 caption and missing fixture member, and re-evaluate the five historical Google OAuth/calendar assertions before counting those cases as regression coverage.

* [P23-T40](docs/audit/p23/p23-t40.md#reservations) — When the calendar list fails to load, explain why disconnect needs a refreshed list before confirmation.

* [P23-T38](docs/audit/p23/p23-t38.md#reservations) — Two existing import groups in settings.py differ from isort defaults.

* [P23-T37](docs/audit/p23/p23-t37.md#reservations) — Existing isort spacing discrepancy in task_surface.py predates the calendar controls.

* [P23-T35](docs/audit/p23/p23-t35.md#reservations) — Align the pre-existing source_add query argument test with the current tool contract.

* [P23-T33](docs/audit/p23/p23-t33.md#operator-follow-up) — Reconcile retained schedules before adopting the shared historical test schema.

* [P22-T98-F7](docs/audit/p22/p22-t98-f7.md) — Keep canonical digest delivery OFF pending separate activation authority and live channel verification.

* [P22-T158](docs/audit/p22/p22-t158.md#limitations) — verify live VK and Telegram discovery and MAX administrator history with authorized test accounts before provider rollout.

* [P22-T157](docs/audit/p22/p22-t157.md) — Preserve shared historical fixtures pending separate schema reconciliation. Keep nine private T100 reversal drill variants separate from [Initial coverage](docs/audit/p22/p22-t170.md).


* [P22-T129](docs/audit/p22/p22-t129.md#scope-left-open) — In-task viewing follows [T164](docs/audit/p22/p22-t164.md). External digest delivery still requires recipient and source authorization checks. Existing delivery and activation are unchanged.

* [P22-T120](docs/audit/p22/p22-t120.md) — Historical worker failures #33 (`unexpected_error`) and #34 (`value_error`) and the cause of partial coverage in authorized retry #35 remain unverified. [T120-F1](docs/audit/p22/p22-t120-f1.md) delivered future output-limit disclosure and exact Job journal attribution; it did not diagnose or reconstruct those runs. No automatic replay.

* [Q-26](docs/audit/q/q-26.md) — If retirement of a stored VK SEARCH anchor is separately authorized, inventory bindings, owner isolation, history and schedules, compare results and prove rollback. [T105](docs/audit/p22/p22-t105.md) closed transfer for two dormant test sources; it did not delete them or authorize wider retirement.

* [P22-T171](docs/audit/p22/p22-t171.md) — T117 threshold notices are private and in-app. Authorize holder-only destinations before any external delivery. First UTC day counts new settlements only. Missed alerts require further usage for retry.
* [P22-T174](docs/audit/p22/p22-t174.md) — On the next authorized VK smoke test, compare real cursor and total behavior with the partial-run display. Keep unconfirmed coverage partial.
* [P22-T173](docs/audit/p22/p22-t173.md) — Verify the intended runtime includes the 0008 lifecycle revision, then verify scheduler rollout and the first completed sweep separately. Monitor replay markers and reconcile unknown delivery states before releasing protected receipts.
* [P22-T172](docs/audit/p22/p22-t172.md) — Verify the target includes the 0007 credit-rate revision and complete P21 identity/grant wiring before managed credits go live. Balances refresh on page load. Live proof remains in [P2-T09](docs/tasks/p2-t09.md).

* [P22-T109](docs/audit/p22/p22-t109.md) — verify live OAuth and usage only on authorized accounts before rollout.
* [P22-T108](docs/audit/p22/p22-t108.md) — check collector write support, Telegram redirect and VK callback on connector changes. Live consent and cloud reads unverified.
* [P22-T94](docs/archive/tasks/p22-t94.md#registered-follow-ups) — F5's object-level digest chat context remains separate. [T98-F7](docs/audit/p22/p22-t98-f7.md) proves early-delivery confirmation and receipts, not the context chip. Do not reopen the accepted [F2 foundation](docs/audit/p22/p22-t94-f2.md) or [F7 comparison](docs/audit/p22/p22-t94-f7.md).
* [P22-T15](docs/audit/p22/p22-t15.md#non-blocking-follow-ups) — revisit tenant guard, same-window reminder re-arm and inbox timing on commitment changes.
* [P16-T06](docs/audit/p16/p16-t06.md#limitations-and-follow-ups) — verify active owner selection, PostgreSQL schedule and live learn/reflect fallback before rollout.
* [P11-T07](docs/audit/p11/p11-t07.md#residual-debt) — [T101](docs/audit/p22/p22-t101.md) retired the production persistence callers. The compatibility exports remain checked by packaging and tooling; review those consumers before removing the exports. Task preparation still reaches config transitively.
* [P7-T09](docs/audit/p7/p7-t09.md#required-follow-ups-owner-approved-not-started) — Prove clean first install on authorized staging. [F1](docs/audit/p7/p7-t09-f1.md) is local evidence only; [P7-T02](docs/tasks/p7-t02.md) can record the staging proof if that exercise is chosen.

### Owner or provider gates

* [P23-T49](docs/audit/p23/p23-t49.md#reservations) and [P23-T51](docs/audit/p23/p23-t51.md#reservations) — Verify live Drive and Yandex journeys with scoped consent, including concurrent same-name creation. Keep P12-T12 activation separate. Track T02 visibility fixtures and T10 browser logo failures reproduced on the baseline.

* [P23-T50](docs/audit/p23/p23-t50.md#reservations) — Verify the calendar journey in a local browser and obtain separate consent for live accounts. Update the T31 form expectations and T16 visibility fixture without weakening access checks.

* [P23-T48](docs/audit/p23/p23-t48.md#reservations) — Claim a separate whole-disk security contract before adding root access; distinct account/tenant/actor-bound names-only or explicitly consented read-only authority, root/membership proofs, bounded traversal, runtime checks and revoke/epoch/restore semantics. Complete synthetic and isolated DB acceptance before separately authorized provider rollout. Real Google/Yandex account/folder and physical browser checks are still required before rollout.

* [P23-T42](docs/audit/p23/p23-t42.md#reservations) — Verify the read-only system folder chooser/permission wording on an authorized synthetic folder in the owner's browser; provider sign-in, renewal and revoke require designated test accounts and separate consent. Do not infer provenance for older local scans or retroactively reclassify independent manual scans; any migration requires an explicit design and owner decision.

* [P23-T39](docs/audit/p23/p23-t39.md#reservations) — Owner reports calendar:calendars.write enabled. Verify creation only with a designated name and owner consent.

* [P23-T38](docs/audit/p23/p23-t38.md#reservations) — Owner confirmed first connection after creating a calendar. Verify popup placement on the actual display.

* [P23-T37](docs/audit/p23/p23-t37.md#reservations) — Local event write control enabled with owner consent in [T40](docs/audit/p23/p23-t40.md#reservations). Verify OAuth renewal and request separate consent before creating, editing or deleting a designated test event.

* [P23-T35](docs/audit/p23/p23-t35.md#reservations) — Verify owner Google linking and return in the actual browser. Service visibility never enables Google login for ordinary accounts.

* [P23-T27](docs/audit/p23/p23-t27.md#operator-follow-up) / [T34](docs/audit/p23/p23-t34.md#operator-follow-up) / [T33](docs/audit/p23/p23-t33.md#operator-follow-up) — Verify Calendar consent, selection and sync with the dedicated client. Live Mail header collection requires separately scoped owner consent.
* [P23-T31](docs/audit/p23/p23-t31.md#operator-follow-up) — Keep create disabled until operator activation, a fresh write grant and a confirmed test event.
* [P23-T18](docs/audit/p23/p23-t18.md#rollout-boundaries) — Before activating external sign-in, verify separately registered Google/Yandex sign-in callbacks and the live account/link flows. Resolve pre-existing mixed-case email collisions or unbound OAuth-only accounts only through separately verified owner recovery; never auto-link by email.

* [P22-T85](docs/audit/p22/p22-t85.md#operational-holds) — Preserve unconfirmed outcomes and historical receipts. Require independent evidence before release or replay. Keep the two [T105 test sources](docs/audit/p22/p22-t105.md) inactive and separate from new searches.
* [P22-T164](docs/audit/p22/p22-t164.md#rollout) — Verify the intended release includes 0004 and check current payer consent before live delegated billing. Production evidence remains with [P2-T09](docs/tasks/p2-t09.md).
* [P22-T166](docs/audit/p22/p22-t166.md#rollout) — Verify the intended release includes 0005, and verify sponsor policy and daily quotas before enabling automatic continuation.
* [P22-T165](docs/audit/p22/p22-t165.md#rollout) — Before enabling scheduled search recovery, verify the intended release includes 0003 and verify reconnect with the intended provider account. Any working-schema upgrade needs separate approval. Preserve populated progress on rollback.
* [P22-T160](docs/audit/p22/p22-t160.md#rollout-boundary) — Before an authorized populated working upgrade across 0001, verify restore with the previous image, roles and original keys. The populated inverse refuses; a newer head does not waive the restore gate.

* [P22-T155](docs/audit/p22/p22-t155.md#rollout-boundary) — 0191 is historical. Before an authorized [existing-database adoption](docs/audit/p7/p7-t10.md) from 0190, inventory skipped labels and prove backup and restore; the supported 0190 transition runs the frozen label bridge. Do not rerun it on a later Initial database or assume a populated inverse is supported.

* [P22-T99](docs/audit/p22/p22-t99.md#next-gates) — Before activating effects, verify historical provenance per cohort, production guards, writer drain, payer and late settlement policy, and signed-in card visibility. Keep both flags off pending separate review against the [T85 stop conditions](docs/archive/tasks/p22-t85.md#order-and-stop-conditions).
* [P22-T98](docs/audit/p22/p22-t98.md#working-rollout-still-gated) — 0185 was the historical rollout floor; verify current schema/image compatibility under the [Initial release graph](migrations/README.md) before startup. A real schedule switch still needs owner approval, one eligible schedule and coordinated drain. Keep flags OFF until approved.
* [P23-T17](docs/audit/p23/p23-t17.md) — verify Google sign-in and [adding another calendar](docs/audit/p23/p23-t43.md#reservations). Gmail and one Google Calendar verified locally.
* [P23-T20](docs/audit/p23/p23-t20.md#live-provider-check) — verify live Yandex Disk grant renewal with fresh owner consent before relying on automatic renewal.
* [P23-T21](docs/audit/p23/p23-t21.md#live-provider-check) — the owner confirmed live Yandex Disk read-only consent and the folder picker succeeded. Register separate Yandex sign-in, Calendar and Mail clients with their callbacks before enabling those flows.
* [P22-T183-F3](docs/audit/p22/p22-t183-f3.md) — check connector.authorize separately before enabling OAuth authorization. Apply 0016 before disconnect.
* [P23-T15](docs/audit/p23/p23-t15.md) — before enabling Disk create, verify the separate write client and renewal, then validate [the confirmation UI](docs/audit/p23/p23-t25.md) in an approved folder. Other effects require separate scope.
* [P23-T23](docs/audit/p23/p23-t23.md) — verify live dual-client consent and renewal before enabling Disk writes.
* [P23-T22](docs/audit/p23/p23-t22.md#live-provider-check) — before relying on automatic renewal for a multi-folder Disk grant, verify shared rotation and workspace disconnect with a separately authorized provider account. Use a separately authorized VK account for a live disconnect check.
* [P8-T34](docs/audit/p8/p8-t34.md) — owner Yandex consent/read/revoke, callback and log checks before pilot. P12-T12 gates immutable bytes and opening originals.
* [P22-T82](docs/audit/p22/p22-t82.md#limitations) — owner billing signal smoke after Jobs fallback removal.
* [P2-T16](docs/audit/p2/p2-t16.md#limitations-owner-closure-decision) — keep checkout off until separately scoped subscription lifecycle, webhook and receipt work.
* [P13-T01](docs/audit/p13/p13-t01.md#checks-that-remain-unrun) — require live CRM, calendar, 1C, desktop, migration and deployment proof per rollout.
* [P18-T07](docs/audit/p18/p18-t07.md) — owner certificates, Windows signing and macOS notarization deferred under D6.
* [P22-T13](docs/audit/p22/p22-t13.md#residual-note-recorded-as-a-tracked-caveat) — verify Jira/Slack credentials, transport and Jira race safeguards before release.
* [P22-T112](docs/audit/p22/p22-t112.md) — verify Yandex discovery continuity before multi-worker deployment. Options expire after 15 minutes and are local to one worker.
* [P22-T75](docs/audit/p22/p22-t75-r3-mock.md) — owner portal access before production Bitrix24 approval, replay and transition scope parity.
* [P22-T92](docs/audit/p22/p22-t92.md) — authorize cloud activation, sync, artifacts, corpus and public migrations separately. Revisit catalog fixture redirect before replay.
* [P22-T93](docs/audit/p22/p22-t93.md) — require authorization for live accounts, OAuth, activation, CRM writes and public migrations.
* [P22-T95](docs/audit/p22/p22-t95.md) — authorize draft worker/tool/result wiring, live generation, upload and publication separately.
* [P23-T10](docs/audit/p23/p23-t10.md#reservations-and-follow-up-hardening) — The [verified disk and history checks](docs/audit/p23/p23-t10-f1.md) are complete. [T13](docs/audit/p23/p23-t13.md) covers same-run comparison. Scope richer cross-service matching separately if explicit deal or invoice IDs no longer suffice.

## Phase navigation

## [P2](docs/phases/p2-usage-spend.md)
## [P4](docs/phases/p4-delivery.md)
## [P5](docs/phases/p5-ai-boundaries.md)
## [P6](docs/phases/p6-lifecycle-privacy.md)
## [P7](docs/phases/p7-operations.md)
## [P8](docs/phases/p8-first-value-ui.md)
## [P9](docs/phases/p9-safe-activation.md)
## [P10](docs/phases/p10-audit-hardening.md)
## [P11](docs/phases/p11-structure.md)
## [P12](docs/phases/p12-domain-workspace-expansion.md)
## [P13](docs/phases/p13-business-foundation.md)
## [P14](docs/phases/p14-bitrix24-crm.md)
## [P15](docs/phases/p15-communication-hub.md)
## [P16](docs/phases/p16-planner-calendar.md)
## [P17](docs/phases/p17-onec-erp.md)
## [P18](docs/phases/p18-local-file-connector.md)
## [P19](docs/phases/p19-document-management.md)
## [P20](docs/phases/p20-proactive-assistant.md)
## [P21](docs/phases/p21-ai-operations.md)
## [P22](docs/phases/p22-universal-tasks.md)
## [P23](docs/phases/p23-task-resources-and-processes.md)
