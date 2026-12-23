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


- [P22-T85](docs/tasks/p22-t85.md) Retire AgentTask after T98–101 and private custody proof — **IN_PROGRESS** · Astra · `Sentinel_578510a59f648191bb49cec0eaae261a` · `P0` · `C5`
- [P22-T101](docs/tasks/p22-t101.md) Remove old stores after T96–100 and T85 comparisons — **IN_PROGRESS** · Codex · [dialogue](codex://threads/01a28b21-2b31-7ac3-81e4-48c7afc75b23) · `P0` · `C5`
- [P22-T105](docs/tasks/p22-t105.md) Private VK SEARCH, isolated development only — **IN_PROGRESS** · Astra · `Sentinel_9385f3090ec081919a038cc2bbfd8f51` · `P0` · `C5`

### Priority P1

- [P22-T141](docs/tasks/p22-t141.md) Today dashboard, workspace switcher and session continuity UX refinements — **IN_PROGRESS** · Antigravity · `conversation://b97f8f59-a745-435a-872a-2598d5dc84e6` · `P1` · `C3`
- [P22-T98-F7](docs/tasks/p22-t98-f7.md) Native manual digest delivery and receipt retention after T98 — **TODO** · unassigned · `Sentinel_40cedf5bf6b88191b565a653048d3fbb` · `P1` · `C5`


- [P4-T01](docs/tasks/p4-t01.md) Delivery recovery on staging — **BLOCKED** · unassigned · — · `P1` · `C3`
- [P6-T01](docs/tasks/p6-t01.md) Retention rollout pending owner approval and backup decision — **BLOCKED** · product-owner · — · `P1` · `C3`
- [P7-T02](docs/tasks/p7-t02.md) One operations proof on staging — **BLOCKED** · unassigned · — · `P1` · `C4`

### Priority P2











- [P22-T114](docs/tasks/p22-t114.md) Optional calendar events for canonical tasks — **IN_PROGRESS** · Codex · `feat/p22-t114-task-calendar` · [dialogue](codex://threads/01a27dff-8382-7762-a23a-99e095e897af) · `P2` · `C4`
- [P22-T142](docs/tasks/p22-t142.md) Task list run state: upward action menu, failure reason, restart, status borders — **READY** · Perch · `cli-cwd-85a8a9acad367c1c` · `P2` · `C3`
- [P22-T94-F7](docs/tasks/p22-t94-f7.md) Cases comparison workspace and version-bound approvals — **IN_PROGRESS** · Astra · `Sentinel_c3f6b25c7fb88191beb2cf8eee804730` · `P2` · `C4`
- [P11-T10-F1](docs/tasks/p11-t10-f1.md) Exercise operator CLI boundaries through public commands — **IN_PROGRESS** · Sol · `Sentinel_c3f6b25c7fb88191beb2cf8eee804730` · `P2` · `C3`
- [P16-T07-F1](docs/tasks/p16-t07-f1.md) Verify real source coverage reaches the run projection — **IN_PROGRESS** · Sol · `Sentinel_c3f6b25c7fb88191beb2cf8eee804730` · `P2` · `C3`
- [P2-T09](docs/tasks/p2-t09.md) Verify billing after production activation — **TODO** · unassigned · — · `P2` · `C4`
- [P12-T12](docs/tasks/p12-t12.md) Files pending activation, provider proof or consumer request — **TODO** · unassigned · [S4](https://github.com/Starck43/social-media-ai/pull/524) · `P2` · `C5`

## Deferred by explicit owner decision

- [P22-T84](docs/tasks/p22-t84.md) Personal VK history after method access and consent — **DEFERRED** · product-owner · `codex resume 01a2707e-70bb-77a2-9f98-ce6147e0bad5` · `P2` · `C3`
- [P2-T08](docs/tasks/p2-t08.md) Shared billing when owner reopens scope — **DEFERRED** · product-owner · `codex resume 01a17835-5608-7112-9a99-af8b09ba405c` · `P3` · `C4`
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

* [P22-T101 DB4](docs/audit/p22/p22-t101.md#db-verification) — Investigate detached `Source.platform` in `tests/collection/test_collected_items.py`. Verify the staged receipt prevents action replay and the published date window filters analysis. Both tests stop before the schedule edits.

* [P22-T101 DB6](docs/audit/p22/p22-t101.md#db-verification) — Reproduce the digest lease timeout and teardown workspace error in `tests/jobs/test_digest_lease_loss.py` only on a disposable database. Verify loss of the claim prevents resend and parked schedules resume. Scope cleanup to fixture-owned jobs and schedules before using shared data.

* [P22-T101 DA](docs/audit/p22/p22-t101.md#da-verification) — Investigate three existing `done` results where `tests/jobs/test_returned_job_failures_db.py` expects `failed`. Verify payer eligibility and whether the handler ran before checking cost, error privacy and the inline result.

* [P22-T101 CR0a and CZ](docs/audit/p22/p22-t101.md#cz-verification) — Compare the Home owner and workspace isolation checks with the personal feed contract. Investigate the missing source names while preserving isolation assertions.

* [P22-T129](docs/audit/p22/p22-t129.md#scope-left-open) — Owner and task-coauthor digest delivery needs a separate recipient/source authorization design and verification. Existing delivery and activation are unchanged.

* [P22-T120](docs/audit/p22/p22-t120.md) — Investigate worker failures #33 (`unexpected_error`) and #34 (`value_error`). The authorized retry #35 finished with partial coverage and a truncated analysis. Check output completeness and missing job attribution in the web analysis attempt journal. No automatic replay.

* [Q-26](docs/audit/q/q-26.md) — Before retiring any stored VK SEARCH anchors after P22-T105, inventory bindings, owner isolation, history and schedules, compare results and prove rollback.

* [P22-T117](docs/audit/p22/p22-t117.md) — Wire quota alerts when a producer is available.

* [P22-T109](docs/audit/p22/p22-t109.md) — verify live OAuth and usage only on authorized accounts before rollout.
* [P22-T108](docs/audit/p22/p22-t108.md) — check collector write support, Telegram redirect and VK callback on connector changes. Live consent and cloud reads unverified.
* [P22-T94](docs/archive/tasks/p22-t94.md#registered-follow-ups) — [F2 foundation accepted](docs/audit/p22/p22-t94-f2.md); F7 comparison UI and approvals; F5 digest chat context coordinated with T98.
* [P22-T15](docs/audit/p22/p22-t15.md#non-blocking-follow-ups) — revisit tenant guard, same-window reminder re-arm and inbox timing on commitment changes.
* [P16-T06](docs/audit/p16/p16-t06.md#limitations-and-follow-ups) — verify active owner selection, PostgreSQL schedule and live learn/reflect fallback before rollout.
* [P11-T07](docs/audit/p11/p11-t07.md#residual-debt) — migrate re-export callers together and isolate task preparation from config.
* [P7-T09](docs/audit/p7/p7-t09.md#required-follow-ups-owner-approved-not-started) — add bootstrap DB tests and prove clean first install on authorized staging.

### Owner or provider gates

* [P22-T99](docs/audit/p22/p22-t99.md#next-gates) — Before activating effects, verify historical provenance per cohort, production guards, writer drain, payer and late settlement policy, and signed-in card visibility. Keep both flags off pending separate review under T85.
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
