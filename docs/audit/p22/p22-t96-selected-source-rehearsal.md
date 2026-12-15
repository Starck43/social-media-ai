# P22-T96.B — selected shared-source rehearsal

**ACCEPTED and integrated.** [PR #647](https://github.com/Starck43/social-media-ai/pull/647) merged into `dev` as `b942e6f79f343dcebe058c1de0218af756b5bdb0`. Audited candidate: `7bff39b06e7279b339b696096110557af30edde8`, tree `01ce605e924f4a5440aa58ef983ff43bbac5df44`. The merge tree has no differences from the accepted candidate.

- [Independent acceptance](https://github.com/Starck43/social-media-ai/pull/647#issuecomment-7713556303): owner-authorized Sol reviewed the full diff and the receipt producer and persistence. Reversal after completion requires a matched run/job/occurrence and exactly one staging and one completion record for each selected source, with reconciled returned counts and attribution. Pending and partial work still holds.
- [Local PostgreSQL evidence](https://github.com/Starck43/social-media-ai/pull/647#issuecomment-7713321685): 11 passed, zero failures or skips on PostgreSQL 15.14, disposable Unix socket and real Alembic 0176; both earlier regressions pass, schema and counts across 139 tables unchanged, cluster cleaned up.
- The corrected source-only checks passed 30/30 on the candidate. The rehearsal covers synthetic tasks with one or two selected shared sources; this is not a product quota.

No working database, live providers, private ownership transfer or production cutover. This increment did not close [T96](../../archive/tasks/p22-t96.md) or [T85](../../tasks/p22-t85.md). No new migration or public apply.
