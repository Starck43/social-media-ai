# P22-T105 B: detached custody proof

This is an isolated PostgreSQL **test model**, not application or migration SQL. It
follows the [reviewed design](https://github.com/Starck43/social-media-ai/blob/d0b6fefe85a3f77ac51ec3e19307e826832c3374/docs/tasks/p22-t105.md#draft-734--canonical-custody-b--2026-12-21).
T105 stays IN_PROGRESS and operationally HOLD. Do not load this SQL into any existing
database. It creates synthetic data and roles in the throwaway cluster made by `run.sh`.

## Smallest proposed boundary

A separate broker connection may call one transition routine with a decision ID.
It has no direct table rights, owner membership, role switching or authorization
flag to reuse. Reviewer and operator are distinct scoped principals. In the
model, both are bound to the tenant through the connection identity and only have
EXECUTE on their respective static entry points. The isolated routine owner is
NOLOGIN, not a migration or table owner. Explicit grants let it read the
decision and same-tenant witness, update only the writer/custody projection and
fence, consume the decision and append a receipt. The two routines run with a
fixed search path and fully qualified data names. The broker/API and the
underlying trust in its login remain to be designed for the application.

The transition locks the ticket and exact lane (NOWAIT), validates the
tenant, original source, first tenure, exact mapped tasks and revision/plan
pin, operator, current personal principal and generation, expiry, expected
writer/fence/cursor and independent witness. Transfer, consumption and receipt
commit together. An in-transaction success is not evidence of a commit;
inspect it from a new connection. Worker/app privileges are unchanged;
even that same operator session cannot follow a successful call with a direct
write in the open transaction.

D0 is positively unused, not inferred from missing logs. Model-only witness
rows are fixture assertions, not observations from a scheduler. Each reverse
decision pins the persisted forward receipt for the current tenant/source/fence;
its stored position, not the caller's current cursor, fixes D0. Reverse at D0
with fresh affirmative evidence for that slot; reverse at D1 only after exact
D0 settlement whose next position equals the persisted D1. A proof of a later
unused position is not a proof about D0. Coexisting conflicting evidence is
HOLD; only an explicit reviewed reconciliation for the same D0 links a prior
UNKNOWN to the selected SETTLED witness. Reconciliation is a fixture, not an
issuer supplied by this model.
The retained witness binds source and fence to the occurrence, next cursor and
stable claim/Run/Job/item references. User-facing display detail may compact;
the witness contains no credentials or content. There is no release based on
age, rebuilt cron dates or a terminal job label; missing/contradictory proof
is HOLD. Before production, review which independent writer can create this
proof, retention/release permissions and the accounting link for any real effect.

## Run, scope and omissions

On a host with PostgreSQL server/client binaries, as a non-root process:

    PGBIN="$(pg_config --bindir)" bash docs/audit/p22/proofs/t105-custody/run.sh

Requires separate login sessions, creation of a private Unix socket and two
temporary server starts. No TCP, supplied DSN, working database, application
process, Alembic, real VK, credentials or provider calls. The script tests the
model on a serially controlled set of role/tenant, commit/rollback, contended
lock, D0/D1, stale/replay/unknown/revoked, deletion and compaction cases.
A separate synthetic witness issuer/compactor is played by the fixture admin.
The model does not implement an effect, an issuer, a worker, an owner delete,
a final retirement, a billing event or real run-history retention; it checks
the gate and untouched state, not cleanup or real recipient access.

On the initial Dot Cloud attempt, 17.12 started then failed to create the
private Unix socket with `Operation not permitted`; it shut down and the
cluster was removed. Full socket runner remains **NOT RUN** on that host. The narrower native
single-user PostgreSQL control below recorded **48/48 PASS**, exit 0, with
fresh backend processes across commits/reopen and two socket-only contention
assertions NOT RUN. It simulates SQL session identity, not login or overlapping
sessions. The cluster was removed. Do not fall back to TCP.

    MODEL_MODE=single PGBIN="$(pg_config --bindir)" bash docs/audit/p22/proofs/t105-custody/run.sh

Lock and actual login evidence still required independently on the final candidate.

## Check against real dev before integration

At dev `65c4eccf5bccf7d1ce6c02dc29fdff7b4b25b901` (numbered head 0188):

- [0176 lifetime guard](https://github.com/Starck43/social-media-ai/blob/59677ed1ec010814f0c123bf0890902ce30d17fd/migrations/versions/0176_p22t96_private_lanes.py)
  and the [model check and reader predicate](../../../../../app/models/collection/source.py)
  currently disallow an active canonical-only private source: the constraint
  requires a legacy FK or inactivity, and the trigger rejects reassignment and
  forces inactivity without a legacy FK. The model does **not** exercise or
  disable them. Future migrated/bootstrap parity needs independent tests and
  a guarded, not ambient, one-use write path in that real schema. Shared
  eligibility must continue to exclude private lanes.
- The [generic handoff](../../../../../scripts/rehearse_collect_handoff.py)
  refuses the owned source. Model row locks are not the app's T85 admission
  fence, revision/pollers, or a real drain. A numbered PostgreSQL rehearsal
  must prove the whole lock protocol, tenant/role graph, rollback and
  fresh-run no-replay before any release.
- [Canonical task deletion](../../../../../app/services/commands/task_deletion.py)
  already compares the preview before cleanup, but the production fingerprint
  and DELETE path in 0188 are not wired to this model's fence. It must reject
  pre-transfer previews and active owners before touching links, run/Job
  history or artifacts. An explicitly approved later retirement must leave the
  original source private and inactive.
- [Ordinary compaction](../../../../../app/services/task_run_history.py)
  clears terminal run inputs/checkpoints/result and eligible Job result/error
  without erasing all identities; the fixture clears mock display detail only.
  Require independently settled compact evidence across the real cadence.
  Integrated local T101 AC scopes source readers and results; it does not supply
  the custody handoff. Later T101 Job FK/retention and T85 switching remain independent. Neither this model nor historical #690/#715/#733
  is evidence for eliminating them or activating a real lane.
