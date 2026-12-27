# T98 combined protected digest and signed Inbox

Fresh dev `7039827cdd420c1c9bb290fb5d0a30c4e37f9e12` + exact digest
process witness [#702](https://github.com/Starck43/social-media-ai/pull/702#issuecomment-7784863283)
`51396c959e667b54f1d2152607082ed6e40ce259` (contains [#701](https://github.com/Starck43/social-media-ai/pull/701#issuecomment-7782464278)
`ba4ae567bb275f62f25225cb82edeaa92222a38a`) + exact signed Inbox
[#703](https://github.com/Starck43/social-media-ai/pull/703#issuecomment-7784710885)
`fa672fba7141101a9fb8a75fc962e53eb4fc4424`. Exact nonshared implementation,
test and migration blobs; shared config/manager edits are the disjoint union.
Digest pre-lock/restore receipt and Inbox typed HOLD registered at separate
existing admission hooks with original order. Q26 changes are outside
protected paths and migrations. Each original Draft stays frozen. Earlier
results apply to their stated revisions only.

One explicit scheduled cohort per path, same current canonical owner and
consenting eligible personal payer where applicable; unproven actors,
history, config and service plans fail closed. All flags default OFF, no
public route, discovery poller, native manual feature, fallback, paid model,
outbound provider, broad payer/mixed-fleet parity or working switch. F7 is
separate; T98 open, T99 waits. A combined PASS is code-only evidence; an
actual pilot requires an eligible confirmed schedule, backup/restore,
current deployment identity, reviewed authority and distinct owner approval.

## One exact independent integration run

Private Unix-only PostgreSQL with no TCP/IP/provider egress, synthetic data
and keys, `DB_SCHEMA=DB_TEST_SCHEMA=t98_protected_drill` for real Alembic.
No stamp: upgrade to **0184** then the sole provisional head
`p22t98_protected_digest`. Only a nullable digest column with no backfill,
no rights/catalog/ACL change; Inbox adds no migration of its own. Verify
all five declared defaults (`DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED`,
`DIGEST_PROTECTED_HANDOFF_ENABLED`, `NATIVE_MORNING_BRIEF_ENABLED`,
`BRIEF_WRITER_SELECTOR_ENABLED`, `BRIEF_PROTECTED_HANDOFF_ENABLED`) are
false before setting disposable test options. Compare 0184↔provisional on
a separate empty/compatible schema with a real re-upgrade; on a disposable
copy containing one real saved synthetic owner confirmation (the same
[#701 receipt exercise](p22-t98.md#protected-digest-owner-confirmed-scheduled-path-701)
under the test cohort), downgrade must refuse and preserve all state. Do not
clear the confirmation to force a pass.

Use root conftest with `DB_SCHEMA=unused_working_schema`,
`DB_TEST_SCHEMA=t98_protected_drill`, both DSNs via the checked socket,
`SECRET_KEY=t98-process-witness-synthetic-v1` and the worker witness
[fixture-only socket URL](p22-t98.md#t98-protected-digest-independent-process-witness).
Only for this disposable invocation, set `DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED=true`
and `DIGEST_PROTECTED_HANDOFF_ENABLED=true`; Inbox fixture controls its own
flags so the unrelated prune checks the shared scheduler while both paths
are available without automatic enrollment.

```bash
D=tests/jobs/test_p22_t98_protected_handoff_db.py
B=tests/social/test_p22_t98_protected_brief_db.py
P=tests/jobs/test_p22_t98_protected_handoff_process_db.py
python -B -m pytest -p no:cacheprovider -o addopts='' -q -rP --tb=short \
  "$P::test_process_restart_has_one_confirmed_writer_against_a_stale_legacy_producer" \
  "$D::test_one_confirmed_digest_resumes_after_new_sessions_and_reverses_at_original_due" \
  "$D::test_already_queued_protected_job_does_not_publish_after_consent_loses_eligible_payer" \
  "$B::test_exact_two_v2_receipts_and_first_restored_v1_preserve_original_alias" \
  "$B::test_held_restored_owner_does_not_block_unrelated_due_schedule[receipt_busy]" \
  "$B::test_owner_can_stop_protected_native_delivery_without_delivery_authority[master_off]" \
  "$B::test_master_off_does_not_open_ordinary_native_settings"
```

Expect 7 nodes. Retain the process branch marker, two real claimed digest
windows with one simulated effect each, exact old successor, no post-revoke
effect, two signed Inbox windows and preserved links first old window,
unrelated prune admitted despite real Inbox receipt contention, and
authenticated one-way OFF stop without opening ordinary configuration.
Same-head DDL/catalog vs independent ACL/owners and table/row fingerprints
must match after fixture cleanup; report sequence advances independently
and remove all temporary processes, schemas and data. No historical suite
reruns, no owner-local ask, no authority for working actions. Separate Sol
review on exactly this frozen combined tree.

## Numbered code-only landing check

[Draft #704](https://github.com/Starck43/social-media-ai/pull/704) carries
the exact accepted [combined checkpoint](https://github.com/Starck43/social-media-ai/pull/704#issuecomment-7785465033)
through the exact accepted [test-only Inbox witness](https://github.com/Starck43/social-media-ai/pull/705#issuecomment-7785645812);
both are historical runs on the provisional edge. The recorded Git parents
identify the exact witness and the freshly fetched dev. The numbered renaming
does not alter application, tests, flags, data, rights, or the migration body.

Use the same private Unix-socket fixture, flags, root conftest and fingerprint
recipe above, but run real Alembic **0184 → 0185**, never stamp. Verify a single
head and that the registration callback skips both directions of the 0185 edge.
Apply 0185 before loading the new ORM code even with every pilot flag OFF.
Compare a separate compatible empty **0184 → 0185 → 0184 → 0185** cycle.
On a separate disposable copy containing a real saved synthetic owner
confirmation, 0185 → 0184 must refuse with
`Cannot remove a recorded protected digest handoff`; do not clear the
confirmation to make the downgrade pass. Verify revision, data, ACL, owners,
catalog and DDL remain unchanged on refusal, and compare same-head suite
fingerprints; report sequence advances separately. Remove both disposable
copies and temporary processes after recording exact exits.

Run the seven exact nodes above plus the [Inbox fresh-process witness](p22-t98-protected-inbox-process.md#exact-run-to-add-after-the-combined-checkpoint)
as **one eight-node invocation**: append
`tests/social/test_p22_t98_protected_brief_process_db.py::test_inbox_process_contenders_restart_restore_and_payer_revocation`
to the same command, with the same fixture-only digest environment flags and
`-rP` so the scheduler branch markers are captured. Record separate outcomes
for both subprocess witnesses, including no duplicate legacy admission and
refusal after payer revocation. Do not rerun the older broad suites. Exact
numbered PostgreSQL and independent Sol verdicts are required before merge;
these instructions are not a PASS.

Owner approved code-only integration after those checks, not a working
migration, enabling flags, a deployment, a real sender, or mixed-version
operation. Manual native delivery and retention remain [T98-F7](../archive/tasks/p22-t98-f7.md);
the staged-native refusal and ordinary legacy manual behavior are unchanged.
T98 stays open until separate review and documented closeout; this candidate
does not start T99.
