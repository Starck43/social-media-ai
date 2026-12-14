# Active queue

Status/owner, execution priority and complexity are authoritative here; scope,
dependencies, documents read and checks live in each linked task card.
Lifecycle: [COLLABORATION](docs/process/COLLABORATION.md#tasks); status transitions:
[state machine](docs/process/COLLABORATION.md#state-machine). Legacy dialogue “—” means
not recorded; source recovery links remain in the card. Assigned an ID: read only
its row. Scan only to choose work or coordinate ownership; do not load the whole
file for one task.

## Priority and complexity

- `P0`: review/correctness/access/data-cleanup blockers; resolve before building on the affected behavior.
- `P1`: safety foundations, first complete product journey and its release evidence.
- `P2`: broader interface hardening and maintainability after the required seams exist.
- `P3`: demand-led preparation and future extension; not a pilot prerequisite.
- `C1`: small isolated documentation/assertion change; low coupling.
- `C2`: bounded single-subsystem work or review; focused compatibility checks.
- `C3`: multi-file subsystem change/integration or external-evidence uncertainty.
- `C4`: cross-interface, persistence/concurrency/security work with substantial verification.
- `C5`: broad cross-cutting/high-uncertainty delivery; plan reviewed slices before implementation.

These are provisional engineering estimates, not elapsed-time promises or model
selection. Complexity includes the **remaining** acceptance/evidence work; review
and registration estimates are not the size of the whole audited system.
Order is global across phases: P0 → P1 → P2 → P3, then row order within each
band. Dependencies, ownership and environmental gates override the next row:
review READY work; fix BLOCKED work only within its owning lane; claim the first
unassigned TODO whose required predecessors/permissions are satisfied. Skip a
gated item, do not idle or mark it accepted. TODO can have unfulfilled predecessors.
Explicit DEFERRED rows are parked separately and never auto-resumed by priority.
Historical statuses and owner-selected deferrals are unchanged by this ranking.

## Execution queue

### Priority P0

- [P22-T85](docs/tasks/p22-t85.md) Final AgentTask retirement and coordinated cutover — **IN_PROGRESS** (56 schedules and bootstrap switched. API, digest, brief and source parity pending. Drain before switch or rollback, no uncertain replay or ID reuse with live claims) · Astra · Dot / AgentTask retirement 2026-12-14 12:45 MSK (`Sentinel_578510a59f648191bb49cec0eaae261a`) · `P0` · `C5`
- [P22-T96](docs/tasks/p22-t96.md) Source isolation and independent lifetime — **IN_PROGRESS** · Astra · Dot / AgentTask retirement 2026-12-14 12:45 MSK (`Sentinel_578510a59f648191bb49cec0eaae261a`) · `P0` · `C5`
- [P22-T97](docs/tasks/p22-t97.md) Independent maintenance identity and bounded dispatch — **TODO** · unassigned · `P0` · `C5`
- [P22-T98](docs/tasks/p22-t98.md) Subscription schedules and signed morning briefs — **TODO** · unassigned · `P0` · `C5`
- [P22-T99](docs/tasks/p22-t99.md) Native effects, launch and action history — **TODO** · unassigned · `P0` · `C5`
- [P22-T100](docs/tasks/p22-t100.md) Canonical commands and Web parity — **TODO** · unassigned · `P0` · `C5`
- [P22-T101](docs/tasks/p22-t101.md) Remove AgentTask storage and compatibility writers — **TODO** · unassigned · `P0` · `C5`


### Priority P1

- [P4-T01](docs/tasks/p4-t01.md) staging operator-recovery evidence — **BLOCKED** · unassigned · — · `P1` · `C3`
- [P6-T01](docs/tasks/p6-t01.md) Deploy-gated retention rollout — **BLOCKED** · product-owner · — · `P1` · `C3`
- [P7-T02](docs/tasks/p7-t02.md) One staging-backed operations proof — **BLOCKED** · unassigned · — · `P1` · `C4`

- [P22-T86](docs/tasks/p22-t86.md) Typed task kinds and source eligibility — **IN_PROGRESS** · Astra · Dot / task kinds and sources 2026-12-14 04:07 MSK · [scope](docs/product/TASK_TYPE_ROLLOUT.md) · `P1` · `C4`
- [P22-T87](docs/tasks/p22-t87.md) Provider-ready public web discovery (O-5 off by default) — **IN_PROGRESS** · Astra · Dot / provider-ready web discovery 2026-12-14 04:07 MSK · [scope](docs/product/TASK_TYPE_ROLLOUT.md) · `P1` · `C3`
- [P22-T88](docs/tasks/p22-t88.md) Web research as a selectable task source — **TODO** (after T86, T87) · unassigned · [scope](docs/product/TASK_TYPE_ROLLOUT.md) · `P1` · `C4`
- [P22-T89](docs/tasks/p22-t89.md) Read-only messenger and mail history intake — **TODO** (after T86) · unassigned · [scope](docs/product/TASK_TYPE_ROLLOUT.md) · `P1` · `C4`
- [P22-T90](docs/tasks/p22-t90.md) Channel-aware correspondence timeline and task context — **TODO** (after T86, T89) · unassigned · [scope](docs/product/TASK_TYPE_ROLLOUT.md) · `P1` · `C4`

### Priority P2

- [P2-T09](docs/tasks/p2-t09.md) production billing verification — **TODO** (gate: production activation/cutover; not claimable before it) · unassigned · — · `P2` · `C4`
- [P12-T12](docs/tasks/p12-t12.md) File workspace: residual slices S1 (lifecycle), S2 (typed actions), and S4 (measurement harness) delivered; remaining scope stays gated (S3 version freshness, P8-T34 byte authority, local-only execution with P18, activation, D21 mutations) — **TODO** (gate: owner activation / reviewed provider capability / consumer contract request; not claimable before it; S1/S2 delivered 2026-11-19, S4 delivered 2026-11-21, increment accepted 2026-11-03 `6433ae6a`/`48caea61`) · unassigned · — · [residual slices](docs/tasks/p12-t12.md#residual-slices-unblock-or-owner-prioritize-first) · [increment audit](docs/audit/p12/p12-t12-increment.md) · `P2` · `C5`

- [P22-T91](docs/tasks/p22-t91.md) Built-in document operations on permitted inputs — **IN_PROGRESS** · Astra · Dot / task kinds and sources 2026-12-14 04:07 MSK (`Sentinel_cc10ed5ca4788191973681f0be1d513e`) · [scope](docs/product/TASK_TYPE_ROLLOUT.md) · `P2` · `C3`
- [P22-T92](docs/tasks/p22-t92.md) Documents, Files and Knowledge task entry points — **TODO** (after T86, T91) · unassigned · [scope](docs/product/TASK_TYPE_ROLLOUT.md) · `P2` · `C4`
- [P22-T93](docs/tasks/p22-t93.md) Authorized work and calendar sources for task types — **TODO** (after T86) · unassigned · [scope](docs/product/TASK_TYPE_ROLLOUT.md) · `P2` · `C4`
- [P22-T94](docs/tasks/p22-t94.md) Remaining menu journeys: explicit ready and unavailable states — **TODO** (after T86) · unassigned · [scope](docs/product/TASK_TYPE_ROLLOUT.md) · `P2` · `C3`
- [P22-T95](docs/tasks/p22-t95.md) Image generation as a typed draft artifact operation — **TODO** (after T86) · unassigned · [scope](docs/product/TASK_TYPE_ROLLOUT.md) · `P2` · `C3`

Registered tooling follow-ups (not phase work; repo-level hygiene):

Business modules P13–P19 ([adapted TZ and review](docs/product/BUSINESS_MODULES.md)); bands set by owner decision D1 ([Q-18](docs/audit/q/q-18-owner-decisions.md)). Their open rows take the band their own marker names; the deferred on-premise form is parked below.

### Priority P3

## Deferred by explicit owner decision

- [P22-T84](docs/tasks/p22-t84.md) Personal VK history and cross-account correspondence verification — **DEFERRED** (owner, 2026-12-14, resume after VK method access and consent) · product-owner · `codex resume 01a2707e-70bb-77a2-9f98-ce6147e0bad5` · `P2` · `C3`
- [P2-T08](docs/tasks/p2-t08.md) corporate/shared billing accounts — **DEFERRED** · product-owner · `codex resume 01a17835-5608-7112-9a99-af8b09ba405c` · `P3` · `C4`
- [Q-12](docs/tasks/q-12.md) Self-service email password recovery for the public phase — **DEFERRED** · product-owner · pre-production: email confirmation first, then recovery · `P3` · `C4`
- [P14-T08](docs/tasks/p14-t08.md) Bitrix24 on-premise authorization form on top of the P14-T09 seam — **DEFERRED** (owner, 2026-11-04: no on-premise customer; resumes with P14-T09) · `P2` · `C3`
- [P20-T05](docs/tasks/p20-t05.md) Review-gated isolated browser execution pilot — **DEFERRED** (owner, 2026-11-14: P20-T12 named no source where an official API and plain fetch fail, and disabled the unconfined Chromium fallback; resume only with an evidenced named source + a new owner decision on infrastructure and cost) · unassigned · [request](https://app.notion.com/chat?t=40fa7457748980d094a100a930619250) · `P3` · `C5`

## Phase navigation

Stable anchors below preserve inbound task-card links. The queue above is the
only status/priority list; phases contain numbered plans and parent relations.

## [P2](docs/phases/p2-usage-spend.md)

Use the P2 cards in the execution queue or the linked parent plan.

## [P4](docs/phases/p4-delivery.md)

Use the P4 cards in the execution queue or the linked parent plan.

## [P5](docs/phases/p5-ai-boundaries.md)

Use the P5 cards in the execution queue or the linked parent plan.

## [P6](docs/phases/p6-lifecycle-privacy.md)

Use the P6 cards in the execution queue or the linked parent plan.

## [P7](docs/phases/p7-operations.md)

Use the P7 cards in the execution queue or the linked parent plan.

## [P8](docs/phases/p8-first-value-ui.md)

Use the P8 cards in the execution queue or the linked parent plan.

## [P9](docs/phases/p9-safe-activation.md)

P9's accepted outcomes and activation boundaries are summarized in the linked phase.

## [P10](docs/phases/p10-audit-hardening.md)

P10's accepted hardening outcomes and limitations are summarized in the linked phase.

## [P11](docs/phases/p11-structure.md)

Accepted P11 outcomes are in the linked parent phase; register new follow-ups in the execution queue.

## [P12](docs/phases/p12-domain-workspace-expansion.md)

Use the P12 cards in the execution queue or the linked parent plan.

## [P13](docs/phases/p13-business-foundation.md)

Shared foundation for business modules; use the P13 cards in the execution queue.

## [P14](docs/phases/p14-bitrix24-crm.md)

Bitrix24 CRM (TZ module 1); use the P14 cards in the execution queue.

## [P15](docs/phases/p15-communication-hub.md)

Unified communication hub (TZ module 2); use the P15 cards in the execution queue.

## [P16](docs/phases/p16-planner-calendar.md)

Planner tasks and calendars (TZ module 3); use the P16 cards in the execution queue.

## [P17](docs/phases/p17-onec-erp.md)

1C:Enterprise (TZ module 4); use the P17 cards in the execution queue.

## [P18](docs/phases/p18-local-file-connector.md)

Local file connector (TZ module 5); use the P18 cards in the execution queue.

## [P19](docs/phases/p19-document-management.md)

Document management (TZ module 6); use the P19 cards in the execution queue.

## [P20](docs/phases/p20-proactive-assistant.md)

Proactive assistant and unified workspace; use the P20 cards in the execution queue.

## [P21](docs/phases/p21-ai-operations.md)

Model catalogs, plan grants and dispatch-safety review; implementation is not activated.

## [P22](docs/phases/p22-universal-tasks.md)

Universal tasks, connectors, decisions and cross-surface migration.

## Questions

- [P8-T34 pilot follow-ups](docs/audit/p8/p8-t34.md) — owner-run live Yandex consent, folder read and revocation before activation, with callback routing and log redaction checked. Require reviewed immutable byte identity and safe native original opening before enabling either in P12-T12. Reconcile shared test_schema drift at 0163 (existing uq_agent_session_tenant_id) under exclusive ownership before shared DB runs.

Q-12 remains owner-deferred. Q-18 is closed (owner decisions D1–D9,
[record](docs/audit/q/q-18-owner-decisions.md)); Q-5 is closed with
[live VK search evidence](docs/audit/q/q-5.md); Q-2 is closed with
[live wall-origin and media evidence](docs/audit/q/q-2.md).
- [Q-19](docs/tasks/q-19.md) Local connector protocol: second-party security review and real-device evidence — **TODO** · open
  The P18-T01 protocol is accepted as a design; no line of it has been exercised by a running system. Tracked so acceptance is
  never read as verification.
- [Q-22](docs/tasks/q-22.md) Local connector: native platform evidence and Windows runtime enablement — **TODO** · owner · P18-T07 accepted with its platform gates recorded rather than closed (owner instruction 2026-11-15); owner asked to revisit at the end of the project · [audit](docs/audit/p18/p18-t07.md) · accepted source `9ca9e47d`, merge `ad7ae24d` · `P3` · `C4`
The P6-T05 audit's two test follow-ups were accepted under [P6-T06](docs/audit/p6/p6-t06.md); the original audit remains historical evidence.

## Accepted with reservations — tracked caveats

Accepted tasks whose audits record actionable caveats not covered by an open
row above (rule: [closed with reservations](docs/process/COLLABORATION.md#acceptance)).
These are mentions, not queue priorities: resume an item by claiming a new
row/card for it, and delete the mention once the caveat is closed or covered by
an open row. Caveats already tracked by open rows (e.g. P18 gates via Q-19/Q-22,
P12-T12 residual slices, P2-T09 production verification) are not duplicated here.

- **P22-T80** #610 verified authenticated entry points and revision history.
  Remaining smoke: successful shared-scenario/settings saves, list-drawer
  chat-launcher clearance on the owner's runtime, and run/job tenant join ·
  [audit](docs/audit/p22/p22-t80.md#retained-follow-up)
- **P22-T82** owner-local billing operator-signal smoke after removal of the Jobs fallback remains unrun; scoped billing tests passed · [audit](docs/audit/p22/p22-t82.md#limitations)
- **P2-T16** subscription lifecycle not delivered (sandbox checkout, verified
  activation, cancellation/expiry/renewal/downgrade, webhook
  authenticity/replay/idempotency, owner-visible receipts); owner closed the
  config-foundation increment, `SUBSCRIPTION_CHECKOUT_ENABLED=false` stays
  default — re-register before any implementation ·
  [audit](docs/audit/p2/p2-t16.md#limitations-owner-closure-decision)
- **P7-T09** required follow-ups not started: committed DB-fixture integration
  tests (empty-success, concurrency, redeploy, populated-without-owner, ideally
  rollback) and stage first-install acceptance on an authorized VPS against a
  clean database (staging proof partly covered by blocked P7-T02) ·
  [audit](docs/audit/p7/p7-t09.md#required-follow-ups-owner-approved-not-started)
- **P11-T07** residual debt: temporary re-export layer (12 production import
  sites + 3 test modules to migrate in one change); `task_preparation` still
  reaches config transitively ·
  [audit](docs/audit/p11/p11-t07.md#residual-debt)
- **P11-T10** retained follow-up: operator-boundary CLI tests assert on source
  text, so a logic regression keeping those strings stays green ·
  [audit](docs/audit/p11/p11-t10.md#retained-follow-up)
- **P13-T01** foundation future gates remain unrun as live evidence: Bitrix24,
  Google/Yandex calendar, 1C endpoint, desktop connector builds/signing,
  migration upgrades, deployment ·
  [audit](docs/audit/p13/p13-t01.md#checks-that-remain-unrun)
- **P16-T06** no real-PostgreSQL scheduled scenario and scheduled learn/reflect
  fallback never exercised live; earliest-owner membership picked before
  `User.is_active` revalidation (auditor suggestion, not in accepted revision) ·
  [audit](docs/audit/p16/p16-t06.md#limitations-and-follow-ups)
- **P16-T07** no end-to-end `_read_sources` → coverage → projection test
  (projection tested on hand-built fixtures shaped like real coverage) ·
  [audit](docs/audit/p16/p16-t07.md#limitations-and-follow-ups)
- **P18-T07** Windows code signing and macOS notarization deferred (D6); the
  follow-up owns certificates, signing identity and notarization ·
  [audit](docs/audit/p18/p18-t07.md)
- **P22-T13** live provider verification unrun: no Jira/Slack accounts, OAuth
  onboarding, operator transport, verified installation or capability release;
  Jira has no CAS or idempotency, so the final read only narrows the race. A
  real transport must bind the exact credential, disallow redirects and
  automatic POST retries, use bounded timeouts and authorize release separately ·
  [audit](docs/audit/p22/p22-t13.md#residual-note-recorded-as-a-tracked-caveat)
- **P22-T15** non-blocking follow-ups in commitments: `_require_tenant()` before
  the is-commitment lookup rejects a future bypass caller;
  `sync_reminder_for_due_change` snooze onto an identical fired window reuses
  `attempt:1` and does not re-arm; `channel='inbox'` publishes at approval time ·
  [audit](docs/audit/p22/p22-t15.md#non-blocking-follow-ups)
- **P22-T75** R3-mock `ac2cc290` is a fixture increment only, so R3-live is not
  a transport swap: the exercised preview/approve/execute is a test-only twin of
  `worklist.JiraTasks`, and the production Bitrix24 flow with parity coverage
  (idempotency key, payload, preview snapshot, approval binding) is still owed;
  `external_task.transition.v1` has `handler=None`, so a live write must resolve
  its scope through the read capability or add a handler. Resume at the owner's
  R3-live portal gate · [audit](docs/audit/p22/p22-t75-r3-mock.md) ·
  [card](docs/archive/tasks/p22-t75.md)
