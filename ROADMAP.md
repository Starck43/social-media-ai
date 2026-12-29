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

No open items.

### Priority P1

- [P22-T176](docs/tasks/p22-t176.md) Plan agent decomposition, task sources and business processes — **IN_PROGRESS** · Codex · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C2`

**[P23 dispatch order](docs/phases/p23-task-resources-and-processes.md)** · Start T01 first. T02 and T03 can start alongside it.
W = earliest wave, one worker per row. Within P23, claim when all IDs after “needs” are accepted in dev and any extra gate is met.
Independent rows may overlap across waves. Take the next eligible Agent row first. Roles indicate expertise, not assignments.

#### W1 · Start independently

- [P23-T01](docs/tasks/p23-t01.md) Agent suggests one task or a chain — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C3` · W1 · Agent · needs none
- [P23-T02](docs/tasks/p23-t02.md) Compatible sources and destinations — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C3` · W1 · Backend · needs none
- [P23-T03](docs/tasks/p23-t03.md) Task tabs and contextual sidebar — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C3` · W1 · UI · needs none

#### W2 · Access, dependencies and execution

- [P23-T04](docs/tasks/p23-t04.md) Scoped folder access and connector dialogs — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C4` · W2 · Connections · needs T02
- [P23-T05](docs/tasks/p23-t05.md) Task dependencies and previous results — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C4` · W2 · Planner / DB · needs T01 + T02
- [P23-T06](docs/tasks/p23-t06.md) Multi-source execution and provenance — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C4` · W2 · Runtime · needs T02

#### W3 · Drafts, picker, scheduler and documents

- [P23-T07](docs/tasks/p23-t07.md) Agent creates linked drafts on approval — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C3` · W3 · Agent · needs T01 + T05
- [P23-T08](docs/tasks/p23-t08.md) Source picker in create and edit — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C3` · W3 · UI · needs T02 + T03 + T04
- [P23-T09](docs/tasks/p23-t09.md) Run prerequisites, decisions and recovery — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C4` · W3 · Scheduler · needs T05 + T06
- [P23-T10](docs/tasks/p23-t10.md) Document chains from agent evidence — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C4` · W3 · Documents · needs T06

#### W4 · Assisted launch and providers

- [P23-T11](docs/tasks/p23-t11.md) Agent helps connect and launch — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C3` · W4 · Agent · needs T07 + T08 + T09
- [P23-T12](docs/tasks/p23-t12.md) Local folder in the task dialog — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C4` · W4 · Browser · needs T06 + T08
- [P23-T13](docs/tasks/p23-t13.md) Cross-service inputs for business tasks — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C4` · W4 · Adapters · needs T06 + T08

#### W5 · Integration

- [P23-T14](docs/tasks/p23-t14.md) End-to-end task and process journeys — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P1` · `C3` · W5 · Integration · needs T11 + T12 + T13

#### Other P1 work

- [P4-T01](docs/tasks/p4-t01.md) Delivery recovery on staging — **BLOCKED** · unassigned · — · `P1` · `C3`
- [P6-T01](docs/tasks/p6-t01.md) Retention rollout pending owner approval and backup decision — **BLOCKED** · product-owner · — · `P1` · `C3`
- [P7-T02](docs/tasks/p7-t02.md) One operations proof on staging — **BLOCKED** · unassigned · — · `P1` · `C4`

### Priority P2

- [P23-T15](docs/tasks/p23-t15.md) Approved file and business writes — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P2` · `C4` · W5 · Actions · needs T13 + owner/provider gate
- [P2-T09](docs/tasks/p2-t09.md) Verify billing after production activation — **TODO** · unassigned · — · `P2` · `C4`
- [P12-T12](docs/tasks/p12-t12.md) Files pending activation, provider proof or consumer request — **TODO** · unassigned · [S4](https://github.com/Starck43/social-media-ai/pull/524) · `P2` · `C5`

### Priority P3

- [P23-T16](docs/tasks/p23-t16.md) Visual process editor — **TODO** · unassigned · [dialogue](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd) · `P3` · `C5` · W6 · UI · needs T14

## Deferred by explicit owner decision

- [P22-T84](docs/tasks/p22-t84.md) Personal VK history after method access and consent — **DEFERRED** · product-owner · `codex resume 01a2707e-70bb-77a2-9f98-ce6147e0bad5` · `P2` · `C3`
- [P2-T08](docs/tasks/p2-t08.md) Corporate billing accounts when owner reopens scope — **DEFERRED** · product-owner · `codex resume 01a17835-5608-7112-9a99-af8b09ba405c` · `P3` · `C4`
- [Q-12](docs/tasks/q-12.md) Password recovery after email confirmation — **DEFERRED** · product-owner · — · `P3` · `C4`
- [P14-T08](docs/tasks/p14-t08.md) On-premise Bitrix24 form on customer demand — **DEFERRED** · unassigned · — · `P2` · `C3`
- [P20-T05](docs/tasks/p20-t05.md) Browser pilot after proven API and fetch gap plus cost approval — **DEFERRED** · unassigned · [request](https://app.notion.com/chat?t=40fa7457748980d094a100a930619250) · `P3` · `C5`

## Questions


### Priority P2


### Priority P3

- [Q-19](docs/tasks/q-19.md) Verify native mounts, ACLs, packaged parsers and real devices before activation — **IN_PROGRESS** · Codex · [dialogue](codex://threads/01a27fd0-4523-7e21-9707-7323a94da95a) · `P3` · `C4`
- [Q-22](docs/tasks/q-22.md) Native platforms and Windows runtime at project end — **TODO** · owner · [decision](https://github.com/Starck43/social-media-ai/pull/489#issuecomment-6892856024) · `P3` · `C4`

## Accepted with reservations — tracked caveats

[Claim separately](docs/process/COLLABORATION.md#acceptance) before resuming. Remove only when resolved or tracked by an open item.

### Maintenance and coverage

* [P22-T98-F7](docs/audit/p22/p22-t98-f7.md) — Keep canonical digest delivery OFF pending separate activation authority and live channel verification.

* [P22-T158](docs/audit/p22/p22-t158.md#limitations) — verify live VK and Telegram discovery and MAX administrator history with authorized test accounts before provider rollout.

* [P22-T157](docs/audit/p22/p22-t157.md) — Preserve shared historical fixtures pending separate schema reconciliation. Keep nine private T100 reversal drill variants separate from [Initial coverage](docs/audit/p22/p22-t170.md).


* [P22-T129](docs/audit/p22/p22-t129.md#scope-left-open) — In-task viewing follows [T164](docs/audit/p22/p22-t164.md). External digest delivery still requires recipient and source authorization checks. Existing delivery and activation are unchanged.

* [P22-T120](docs/audit/p22/p22-t120.md) — Historical worker failures #33 (`unexpected_error`) and #34 (`value_error`) and the cause of partial coverage in authorized retry #35 remain unverified. [T120-F1](docs/audit/p22/p22-t120-f1.md) delivered future output-limit disclosure and exact Job journal attribution; it did not diagnose or reconstruct those runs. No automatic replay.

* [Q-26](docs/audit/q/q-26.md) — Before retiring any stored VK SEARCH anchors, inventory bindings, owner isolation, history and schedules, compare results and prove rollback.

* [P22-T171](docs/audit/p22/p22-t171.md) — T117 threshold notices are private and in-app. Authorize holder-only destinations before any external delivery. First UTC day counts new settlements only. Missed alerts require further usage for retry.
* [P22-T174](docs/audit/p22/p22-t174.md) — On the next authorized VK smoke test, compare real cursor and total behavior with the partial-run display. Keep unconfirmed coverage partial.
* [P22-T173](docs/audit/p22/p22-t173.md) — Local public reached 0008. Verify scheduler rollout and first completed sweep separately. Monitor replay marker volume and reconcile unknown delivery states before releasing protected receipts.
* [P22-T172](docs/audit/p22/p22-t172.md) — Local Initial reached 0008. Finish P21 identity and grant wiring before managed credits go live. Balance snapshots refresh on page load. Verify actual billing in [P2-T09](docs/tasks/p2-t09.md).

* [P22-T109](docs/audit/p22/p22-t109.md) — verify live OAuth and usage only on authorized accounts before rollout.
* [P22-T108](docs/audit/p22/p22-t108.md) — check collector write support, Telegram redirect and VK callback on connector changes. Live consent and cloud reads unverified.
* [P22-T94](docs/archive/tasks/p22-t94.md#registered-follow-ups) — [F2 foundation accepted](docs/audit/p22/p22-t94-f2.md); [F7 comparison and approvals accepted](docs/audit/p22/p22-t94-f7.md); F5 digest chat context coordinated with T98.
* [P22-T15](docs/audit/p22/p22-t15.md#non-blocking-follow-ups) — revisit tenant guard, same-window reminder re-arm and inbox timing on commitment changes.
* [P16-T06](docs/audit/p16/p16-t06.md#limitations-and-follow-ups) — verify active owner selection, PostgreSQL schedule and live learn/reflect fallback before rollout.
* [P11-T07](docs/audit/p11/p11-t07.md#residual-debt) — migrate re-export callers together and isolate task preparation from config.
* [P7-T09](docs/audit/p7/p7-t09.md#required-follow-ups-owner-approved-not-started) — prove clean first install on authorized staging.

### Owner or provider gates

* [P22-T85](docs/audit/p22/p22-t85.md#operational-holds) — Preserve unconfirmed outcomes and historical receipts. Require independent evidence before release or replay. Keep the two [T105 test sources](docs/audit/p22/p22-t105.md) inactive and separate from new searches.
* [P22-T164](docs/audit/p22/p22-t164.md#rollout) — Verify Initial through 0004 and payer consent before live delegated billing. Production evidence remains with P2-T09.
* [P22-T166](docs/audit/p22/p22-t166.md#rollout) — Verify Initial through 0005, sponsor policy and daily quotas before enabling automatic continuation.
* [P22-T165](docs/audit/p22/p22-t165.md#rollout) — Before enabling scheduled search recovery, apply Initial through 0003 under separate working DB approval and verify reconnect with the intended provider account. Preserve populated progress on rollback.
* [P22-T160](docs/audit/p22/p22-t160.md#rollout-boundary) — Before upgrading a populated working database to `0001`, verify backup restore with the previous image, roles and original keys; populated downgrade refuses. Working deployment requires separate approval.

* [P22-T155](docs/audit/p22/p22-t155.md#rollout-boundary) — Before applying 0191 to working data, independently inventory skipped labels and verify a pre-upgrade backup and restore. Populated downgrade deliberately refuses; working-schema application requires separate owner approval.

* [P22-T99](docs/audit/p22/p22-t99.md#next-gates) — Before activating effects, verify historical provenance per cohort, production guards, writer drain, payer and late settlement policy, and signed-in card visibility. Keep both flags off pending separate review against the [T85 stop conditions](docs/archive/tasks/p22-t85.md#order-and-stop-conditions).
* [P22-T98](docs/audit/p22/p22-t98.md#working-rollout-still-gated) — separate owner approval before a real schedule switch; verify 0185 before startup, one eligible schedule and coordinated drain. Keep flags OFF until approved.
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
