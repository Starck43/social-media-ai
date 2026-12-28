# P22-T85 — Owner-local read-only inventory · 2026-12-28

At `9e46e5fbe66da09357f1409d4c59cdad3e7cd0a4` the coordinator checked
`localhost:5432/social_manager.public`, PostgreSQL 15.14, historical
`0191`. The [retired storage check](../../scripts/inspect_legacy_tasks.py)
returned `profile=retired`, `catalog_matches=true` and zero stores, inbound
foreign keys, triggers on the old tables, routine leads and other normal
dependencies. This installation is separate from the fresh PostgreSQL 16
Initial graph. No migration, replay, activation or provider call.

## Observed cohorts and disposition

All 16 workspaces were active. Each had eight enabled maintenance cursors
and no missing defaults. Of 128 last receipt states, 72 were `done` and
56 were `awaiting_first_run`. All 128 decisions were `maintenance`.
Every enabled cursor had a next due time. Leave those times unchanged.
The review checks the scheduler identity, job and audit record and next due
for recorded admissions. A first run has no admission to check. The
report does not establish handler success or compare every due time to a
prior snapshot.

The counts below identify cohorts without publishing workspace or actor
IDs. Admission columns overlap. Every historical `scheduling.task_admit`
event lacks a resolvable schedule after contraction.

| Workspaces | Admissions per workspace | Missing Job | Detached Job | Legacy cursor reference | Disposition |
| ---: | ---: | ---: | ---: | ---: | --- |
| 1 | 8,032 | 8,029 | 3 | 3 | Hold eight uncertain jobs and both inactive, unmapped private sources. |
| 1 | 8,023 | 8,020 | 3 | 3 | Preserve historical admission references. |
| 14 | 0 | 0 | 0 | 0 | Keep existing maintenance ownership. No historical admission evidence from this query. |

Across all workspaces, 16,049 of 16,055 admissions lacked a Job. Six
joined a detached Job and six matched a cursor's legacy receipt. No open
jobs or runs, conflicting job references or brief writer references were
observed. [Billing inspection](../../scripts/inspect_task_billing.py)
counted two LLM attempts with missing Jobs and no other nonzero reference
counts. Preserve the attempts and audits. Missing Jobs cannot establish
settlement.

The eight unconfirmed jobs had eight distinct same-workspace runs and
each matched its run's initial Job. Seven were unknown and one cancelled.
All eight had a principal and payer recorded and none had a legacy job
reference. Presence alone does not verify identity, authorization or
payment. The [earlier T101 sample](../archive/tasks/p22-t101.md#observed-access-and-data)
had nine pairs including two cancellations and one unmatched LLM attempt.
The [key comparison](#historical-key-comparison) below explains the count difference only. Retain
the [94 archived outcomes](p22-t85.md#observations-and-disposition)
separately. Do not replay, delete or infer a successful outcome.

## Reverse lookup and stop conditions

The coordinator also started from canonical runs and left-joined their
initial Jobs by workspace and Job ID. All seven unknown runs and three
cancelled runs retained Job IDs. All seven unknown runs and only one
cancelled run had a matching Job. No retained Job ID matched a foreign
workspace. Each of the ten runs had a principal, payer and non-null result.
None retained an encrypted checkpoint. Result contents were not read.
A result alone cannot settle an uncertain effect.

The follow-up counted zero digest subscriptions, subscription occurrences
and maintenance consents. None of the 128 cursors referenced a last or
legacy consent. Six cursors had `legacy_receipt=true` and 122 had
`legacy_receipt=false`. Do not infer payer authority or delivery permission.

## Historical key comparison

[Owner authorization](codex://threads/01a2b922-2e87-7f42-8984-8056291c3ebd)
covered one isolated restore and local read-only comparison. At 08:49 UTC
on 2026-12-28 all ten triples of workspace, run and initial Job ID matched
between the [T101 backup](../archive/tasks/p22-t101.md#local-operator-record)
from Dec 26 (0188) and localhost:5432/social_manager.public (0191).
No run changed status in this cohort.

| Run status | Initial Job in 0188 | Initial Job in 0191 | Runs |
| --- | --- | --- | ---: |
| Unknown | Present | Present | 7 |
| Cancelled | Present | Present | 1 |
| Cancelled | Present | Absent | 1 |
| Cancelled | Absent | Absent | 1 |

All eight current unconfirmed pairs matched the earlier nine by exact key.
The ninth was the cancelled run whose Job was present only in 0188.
The other missing Job was already absent in 0188. Neither the reason for
the absence nor any external outcome follows from the comparison. Preserve
all holds and receipts. Require independent audit and outcome evidence
before release. No replay, settlement, activation or change to T105.

Source `eb6949460174e94d39d236c353b18ce61f1e6952`, PostgreSQL 15.14.
Verified the dump against SHA256SUMS and checked `pg_restore -l`.
The first atomic restore stopped because the fresh database already had
an empty public schema. Renamed that empty schema in the disposable
cluster and repeated `pg_restore -1 -O -x -d t85_snapshot` with the same
dump on its private Unix socket with TCP disabled. Exit 0.

The local temporary Python check exited 0. On each connection verify the
target, revision, read-only mode and absence of row filtering on tenants,
runs and jobs. Use the settings below and one repeatable-read transaction
per database. For each workspace select the unknown and cancelled runs
with their initial Job IDs. Left join Jobs by ID and require every present
Job to reference the same workspace and run. Require each Job matching
the three uncertainty predicates below to belong to that matched set.
Compare both sets of triples in memory across snapshots, including both
set differences, status and presence. Only aggregate counts were output.
No payloads selected. The temporary server was stopped after checking
for other clients. Socket, data directory and local comparison script removed.

## Reproduction on an authorized target

The coordinator ran
`PYTHONPATH=$PWD /Users/admin/Projects/social-media-ai/.venv/bin/python -B .agents/tmp/owner/verify.py`.
Exit 0. The temporary wrapper was local only. To reproduce its checks, use the
project settings with debug logging off. Verify the URL host, port,
database, empty URL query and schema against the target above before
connecting. Set asyncpg `server_settings` on every connection to
`default_transaction_read_only=on`, `statement_timeout=12000` and
`lock_timeout=1000`. Check `SHOW transaction_read_only` and
`SELECT version_num FROM public.alembic_version` before reading
`SELECT id,is_active FROM public.tenants ORDER BY id`. The calls used
separate read-only transactions, so totals are observations over the run.

1. Await `scripts.inspect_legacy_tasks.storage_review(retired=True)` once.
2. Within `tenant_scope(t)` for each authorized workspace, await that
   module's `schedule_review(t)` for active workspaces, then
   `admission_audit(t)`, `execution_audit(t)` and `brief_writer_audit(t)`.
   Await `scripts.inspect_task_billing.billing_review(t)`. Aggregate counts
   only. Group workspaces by their nonzero review and hold counts.
3. In a scoped `async_session_maker()` transaction execute the two SQLAlchemy
   `text()` queries below. Bind `t` to the workspace ID, `c` and `u` to
   `OPERATOR_CANCELLED_ERROR` and `OUTCOME_UNCONFIRMED_PREFIX` from
   `app.jobs.recovery_policy`, and `b` to `ATTEMPT_BUDGET_STOP_PREFIX`
   from `app.jobs.attempt_budget`.

```sql
SELECT count(*) AS n, count(DISTINCT r.id) AS runs,
       count(*) FILTER (WHERE r.status = 'unknown') AS unknown,
       count(*) FILTER (WHERE r.status = 'cancelled') AS cancelled,
       count(*) FILTER (WHERE r.job_id = j.id) AS initial,
       count(r.principal_id) AS principal, count(r.payer_user_id) AS payer,
       count(*) FILTER (WHERE j.agent_task_id IS NOT NULL) AS legacy
FROM public.jobs j
LEFT JOIN public.task_runs r ON r.tenant_id = j.tenant_id AND r.id = j.task_run_id
WHERE j.tenant_id = :t
  AND (j.error = :c OR starts_with(j.error, :u) OR starts_with(j.error, :b));

SELECT count(*) FILTER (WHERE lane_private) AS private_count,
       count(*) FILTER (WHERE lane_private AND is_active) AS private_active,
       count(*) FILTER (WHERE lane_private AND owner_card_id IS NULL) AS private_unmapped
FROM public.social_sources WHERE tenant_id = :t;
```

For the follow-up, group `public.task_runs r` by `r.status` for
`r.status IN ('unknown','cancelled')` with
`LEFT JOIN public.jobs j ON j.tenant_id = r.tenant_id AND j.id = r.job_id`.
Count rows, `r.job_id`, `j.id`, `r.principal_id`, `r.payer_user_id`,
`r.checkpoint_encrypted` and `r.result`. Check separately for an existing
Job with the same ID and a different tenant. Count rows in
`public.digest_subscriptions`, `public.digest_subscription_occurrences`
and `public.maintenance_consents`. For the maintenance totals use

```sql
SELECT count(*), count(DISTINCT tenant_id),
       count(*) FILTER (WHERE enabled AND next_run_at IS NULL) AS missing_due,
       count(*) FILTER (WHERE legacy_receipt) AS legacy_true,
       count(*) FILTER (WHERE NOT legacy_receipt) AS legacy_false,
       count(last_consent_id), count(legacy_consent_id)
FROM public.maintenance_schedules;
```

The inspection made no changes to reverse. Keep [T105](../archive/tasks/p22-t105.md#scope-and-gates)
on hold and [digest delivery](../audit/p22/p22-t98-f7.md) disabled.
A future reversal must retain later receipts and follow the
[coordinated procedure](../archive/tasks/p22-t85.md#coordinated-transition-and-rollback).
