# Proposal (unregistered) — Operational private VK SEARCH cutover after T96 Variant A

Only a candidate for a separately approved ROADMAP card. No task ID, reservation, active owner, code,
migration, production access or deployment approved here. [T96 Variant A](p22-t96.md#variant-a-closeout-proposal--rehearsal-only)
is disposable proof, not an operational readiness verdict. Apply [T85's order and stop conditions](p22-t85.md#order-and-stop-conditions)
and the [task storage contract](../product/TASK_AUTOMATION.md#target-storage). Real owner data, working database,
drain, activation and final verification stay with owner/local operators after separate authorization.

## Scope and gates

1. **Trust before authority.** Establish a separately reviewed issuer that attests finalized personal VK OAuth
   success after durable commit, for the exact credential generation, verified subject, app, provider, approved
   VK method/scope mapping and tenant. Fence all writers, late completion, rotation and revocation, including
   worker restart and one-time consumption. An epoch, a payer receipt, matching IDs, a mock signature or
   consent for another provider is never proof of private VK SEARCH access. No fallback key.
2. **Lifecycle and authorized callers.** Bind a distinct decision and independent reviewer to task, version,
   revision/plan digest, binding, source, tenant, principal, credential generation, expiry and revocation.
   Recheck at publication, manual/scheduled admission, each provider request and authorized result, history
   and replay reads. Verify stale, foreign, revoked, deleted and ambiguous cases fail closed without widening
   generic eligibility or exposing tokens. Explicitly preserve authorized historical provenance and existing
   hard-delete semantics; do not manufacture new rights from retained rows.
3. **Service roles and recovery.** Verify a least-privilege separation between normal app/worker, migrations,
   trusted issuer and separately authorized operator/reviewer. Prove role/permission fingerprints, exact one-use
   custody, drain/version/fingerprint fencing, one poller, immutable first tenure and a persisted first unconsumed
   cursor across separate committed transactions and restarts. Rehearse forward and reversal against an
   isolated restored copy, with blocked/unknown outcomes, conflicting claims and settled receipt, payer and
   ledger checks. Preserve job/run links, history and idempotency; never replay an uncertain effect. Do not
   promote the disposable schema owner's privileges or table-lock wiring into an online runtime.
4. **Real cutover is a new decision.** Before any owner-local action, get explicit permission for the named
   cohort, target, fresh backup/restore proof, exact numbered migration and binaries, verified stopped writers
   and workers, and rollback plan. Verify real provenance independently; no guessed historical classifications
   or inferred consent. Abort on missing proof, extra dependencies, unresolved queued effects, schema drift
   or contention. Under authorized drain, move only the reviewed original source (no shared interval), preserve
   first tenure, resume one verified owner and validate the real receipts locally. Reverse only from a settled
   checkpoint at the first unconsumed occurrence, retaining new history. No blanket public apply.

## Acceptance

Separate exact-SHA code, migration, independent audit and owner-local rollout evidence. Report exercised versus
unexercised cases and exact stop conditions without including private data. Synthetic completion may be recorded
separately from the release, but never removes a live dependency. Do not change T85 retirement or T97 sequencing
through this proposal.
