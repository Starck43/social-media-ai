# T98 signed Inbox process witness

Stacked test-only subincrement after frozen combined [Draft #704](https://github.com/Starck43/social-media-ai/pull/704)
[55b78c150b3630f15ccd0a75b713bd48fed19abe](https://github.com/Starck43/social-media-ai/commit/55b78c150b3630f15ccd0a75b713bd48fed19abe).
Checked dev at 7039827cdd420c1c9bb290fb5d0a30c4e37f9e12. The existing
T98 Astra claim stays IN_PROGRESS. Own only the new Inbox process test,
this evidence and the pointer in the T98 card. Rechecked open Drafts #701–#704: the T98 card is the intentional stack
overlap with #704, and the distinct digest process test in #702 stays
read-only. The combined Draft, other tests, application and migration blobs
are unchanged. No migration number is assigned here. T98-F7 and T99 are
separate.

The test follows the [T85 coordinated transition](../archive/tasks/p22-t85.md#coordinated-transition-and-rollback)
on one isolated, ordinary-shaped Inbox cohort with the existing authorized
recipient and eligible synthetic personal payer. A separate old scheduler
reads the active signed alias and its next due, closes that read transaction
and waits on a pipe. After the same due has been moved to native custody,
release that stale contender with two independently started native schedulers
using the real admission functions. Require exactly one native admission,
no extra alias job, and a real claimed worker in a new process.

A fresh scheduler reopens the next due using committed first-window custody
and receipt data; a separate worker settles the second window. After the
bounded reversal a new scheduler reopens the same original alias and admits
exactly the first unconsumed legacy due. A separate replay of that claim
request cannot duplicate it. Reopen all retained signed v1/v2 links through
the original recipient and verify four personal Inbox receipts with no
external delivery rows or extra events. Admit the following legacy job
while authorized, revoke that synthetic payer in a committed transaction,
then require a fresh real claimed worker to skip publication and another
scheduler to refuse later admission. The test deliberately leaves that last
job's skipped result visible until fixture teardown.

All child processes execute the same binary and use an explicit pipe protocol,
distinct process IDs, and closed observation transactions, without sleeps.
Their environment is allowlisted and their working directory contains no
ambient dotenv or credentials. The application uses the exact checked
private Unix PostgreSQL socket; child Python IP sockets and name resolution
are denied and external sends are trapped. Never route real data, start a
fleet, dispatch to a real provider, or accept a parallel or mixed-binary
cutover based on this witness. It is evidence for one cohort, not approval
to deploy, number a migration, access a working DB or activate any flag.

## Exact run to add after the combined checkpoint

Use the [combined fixture and migration recipe](p22-t98-protected-combined.md#one-exact-independent-integration-run):
a disposable private PostgreSQL Unix socket only, with TCP and
IP/provider egress denied; no stamp; target schema `t98_protected_drill`,
synthetic secret `t98-process-witness-synthetic-v1` and a scratch schema
different from the configured working schema under root conftest. Reuse the
combined exact-head DDL, owner/ACL and table/row fingerprints, record
sequence-only changes separately and remove the fixture processes/data.
Do not rerun the current #704 suite in parallel.

    python -B -m pytest -p no:cacheprovider -o addopts='' -q -rP --tb=short \
      tests/social/test_p22_t98_protected_brief_process_db.py::test_inbox_process_contenders_restart_restore_and_payer_revocation

The single node is for real PostgreSQL, not a source-only pass. Author
checks cover code style and collection only. Isolated execution and the
independent verdict for the exact stacked head are pending.
