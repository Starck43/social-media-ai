# P11 — Structure, interfaces and scale readiness

[Product direction](../product/PRODUCT_PLAN.md#foundation-directions) · [ROADMAP](../../ROADMAP.md#p11)

**Phase status: DONE 2026-10-31.** All registered selected items below are accepted.
The modular-monolith boundaries, shared use-cases, supported tooling and operator
contracts are delivered within each audit's limits. Conditional enterprise/locale/
capacity specifications remain subject to their recorded selection and rollout
gates; phase completion is not production deployment evidence.

Final accepted source: `ae2c877dd3e467dbaa1cea4b0ecad6d2d7399c01` (commit date
2026-10-31); integrated `3130a1aa635942eb964611ed650e6d1d9379a2b1` (2026-10-31).
[Detailed plan and sequencing history](https://github.com/Starck43/social-media-ai/blob/3130a1aa635942eb964611ed650e6d1d9379a2b1/docs/phases/p11-structure.md).

## Accepted outcomes

1. [P11-T01](../audit/p11/p11-t01.md) — structural audit and reconciliation — DONE 2026-10-27 (accepted `58f6ddfb`).
2. [P11-T02](../audit/p11/p11-t02.md) — register follow-ups, queue priority and complexity — DONE 2026-10-27 (accepted `08fa36d4`).
3. [P11-T03](../audit/p11/p11-t03.md) — Offline CI safety net and supported baseline (R-01) — DONE 2026-10-27 (accepted `0d154532`).
4. [P11-T04](../audit/p11/p11-t04.md) — Shared canonical task-plan CREATE preparation across five adapters — DONE 2026-10-27 (accepted `ef2f7030d9f5f8e6b8e3fe0e53c5734dbaf10cfe`, integrated `8fc84585a9f188b48799e02984fd12f4f2ac73da`; PR #263).
5. [P11-T05](../audit/p11/p11-t05.md) — Explicit CREATE transaction ownership and recoverable post-commit steps — DONE 2026-10-27 (accepted `393b73bb15cddf57e23b0b8a15514aea8e1286e5`, integrated `bb8d4385cee477fab39d52ad73a68936400f0ab6`; PR #264).
6. [P11-T06](../audit/p11/p11-t06.md) — Typed launch contracts, safe errors and allowlisted receipts — DONE 2026-10-27 (accepted `d2c5c91936766715c71dbdebb559aaa814dae346`, integrated `1ce7dcb8d53faaa1b6b6a3bb7e4e086d60c8bfba`; PR #266).
7. [P11-T07](../audit/p11/p11-t07.md) — Incremental package-boundary enforcement (R-05) — DONE 2026-10-28 (accepted `f6fbbdaf`, integrated `5eb9c5f6`; PR #268).
8. [P11-T08](../audit/p11/p11-t08.md) — Bounded API lists, safe request correlation and atomic actor/workspace launch budgets — DONE 2026-10-29 (accepted `d1657d1691c4a71570162a1c795d5cafa44a5f49`; PR #278).
9. [P11-T09](../audit/p11/p11-t09.md) — Fail-closed typed agent-tool registration (R-07) — DONE 2026-10-28 (accepted `937a435083e99aa80546510f2cf275fc8101eca9`, integrated `7a89a2b0510ec1588535d80a7adeed0f15ea025f`; PR #273).
10. [P11-T10](../audit/p11/p11-t10.md) — Operator CLI boundaries and machine-output contract — DONE 2026-10-28 (accepted `e1dec81d`, integrated `1506d98d`; PR #267).
    - [P11-T10-F1 — Operator CLI behavior coverage](../audit/p11/p11-t10-f1.md). **DONE** (2026-12-24 MSK; accepted `8a6055cb`, integrated `105d80b6`, [#751](https://github.com/Starck43/social-media-ai/pull/751)).
11. [P11-T11](../audit/p11/p11-t11.md) — **DONE 2026-10-29**: web/admin decomposition accepted; loader/type-introspection corrections and application/HTTP/DB checks PASS. Accepted `3c793a24c5c9f4c2356663db1dc3f1c4480973fc`; merged `edfd34e321a54147b7d2969418738f0e5f712a8f` without deployment.
12. [P11-T12](../audit/p11/p11-t12.md) — Durable action-audit contract and support correlation (R-10) — DONE 2026-10-29 (contract accepted `b59877ea`, integrated `c8d019ae`, PR #269; persistence accepted and merged `6ab81b14` in `bc41326a`, PR #272 — see [implementation audit](../audit/p11/p11-t12-impl.md); no deployment, retention policy applies from the workspace plan).
13. [P11-T13](../audit/p11/p11-t13.md) — Manager and execution-module decomposition (R-11) — DONE 2026-10-29 (accepted `ecec9ef3`, merged `8b470c08`, PR #276; 76 passed + 10 subtests on real PostgreSQL).
14. [P11-T14](../audit/p11/p11-t14.md) — Canonical model imports and semantic helper reuse (R-12) — DONE 2026-10-28 (accepted `a6568189f890bd225763eb4525b1964893bd50b4`, merged `829a8da8aaefe7ccda517cf941260353ee4ed77b`; PR #275).
15. [P11-T15](../audit/p11/p11-t15.md) — Reproducible package and configuration contract (R-13) — DONE 2026-10-27 (accepted `2c4c6e5566a61f6a9b02967db1a152e4fa1140e7`).
16. [P11-T16](../audit/p11/p11-t16.md) — Test and reference navigation without evidence loss (R-14) — DONE 2026-10-27 (accepted `bd6120cfb698f0bc71481660c4356312985068cf`).
17. [P11-T17](../audit/p11/p11-t17.md) — Localizable presentation boundaries (R-15) — DONE 2026-10-29 (accepted `de03fc20`, merged `c20edcab`, PR #282; Russian-only catalog with `ru` fallback and stable message IDs at presenter/LLM error boundaries).
18. [P11-T18](../audit/p11/p11-t18.md) — DONE 2026-10-31: specification accepted; implementation requires a selected capability (accepted `2245dc46508f5c68f03dc3e1354a134ee851a573`, merged `fbcc3e3bd665847ad33a211bff949f4c9e79e4b7`; PR #283).
19. [P11-T19](../audit/p11/p11-t19.md) — DONE 2026-10-31: specification accepted; implementation/measurement gates remain (accepted `c55c07df96fa7c9d98f06377e8a641d4b92102da`, merged `10e74925e1bb552cf66e255d1ef2d95a4d9a8dfd`; PR #284).
20. [P11-T20](../audit/p11/p11-t20.md) — Select and specify bounded enterprise requirements (R-18) — DONE 2026-10-27; owner retained the current identity scope (accepted PR #265, `f4ecdceb`).
21. [P11-T21](../audit/p11/p11-t21.md) — minimal task-reading path and removal of redundant audit navigation — DONE 2026-10-27 (accepted `401ee050`).
22. [P11-T22](../audit/p11/p11-t22.md) — host shared working principles in the project rules — DONE 2026-10-27 (accepted `59027292`).
23. [P11-T23](../audit/p11/p11-t23.md) — Split agent-task documentation by reader — DONE 2026-10-29 (accepted `363a26e1`; owner-waived tests, docs-only).
24. [P11-T24](../audit/p11/p11-t24.md) — Reproduce schema guard objects in the metadata-built test schema — DONE 2026-10-28 (rebuilt-schema billing 46/46, drift test deterministic).
25. [P11-T25](../audit/p11/p11-t25.md) — Realign the model-layout fixtures with the migrated schema — DONE 2026-10-28 (accepted `a6568189f890bd225763eb4525b1964893bd50b4`, merged `829a8da8aaefe7ccda517cf941260353ee4ed77b`; PR #275).
26. [P11-T26](../audit/p11/p11-t26.md) — DONE 2026-10-31: canonical model paths; obsolete shims removed; import/layout, fixture and offline checks passed (accepted `f955448f8387aca45a4475efeb2d2cd44ad18928`, merged `b8f372f0de16a0f512a0b6802367573737f78329`; PR #285).
27. [P11-T27](../audit/p11/p11-t27.md) — DONE 2026-10-31: admin console hardening and live integration verification accepted at `1d740aa3`; merged by PR #286 at `d66e9f8c8ff1a313f5350b674c50f1ef651e1c29`.
28. [P11-T28](../audit/p11/p11-t28.md) — DONE 2026-10-31: workspace deletion reserved to superuser; retained audit protected; merged with P11-T27 by PR #286.
29. [P11-T29](../audit/p11/p11-t29.md) — DONE 2026-10-31: reviewed workspace deletion, permanent platform audit and live PostgreSQL/Safari acceptance (accepted `ae2c877dd3e467dbaa1cea4b0ecad6d2d7399c01`, merged `3130a1aa635942eb964611ed650e6d1d9379a2b1`; PR #297).

## Process follow-ups

- [P11-T35](../audit/p11/p11-t35.md) — DONE 2026-11-10: acceptance requires verified integration (mergedAt, merge commit, ancestry, fresh `dev` tree) and mandatory Alembic-baseline/DB evidence (accepted `fce83c68ce991f0361f48543ce364a3a618411f0`, merged `eb8d11bdbbce9bf26646273cde86c7f478f017a8`; PR #458, docs-only).
- [P11-T36](../audit/p11/p11-t36.md) — DONE 2026-11-10: `schema_inventory.py` accepts the application DSN and needs no secret; `.env` is read from the working directory (accepted `bcc7bce5`, merged `068c2239`, PR #459; 4 unit tests, live `test_schema` snapshot with the environment unset).
- [P11-T37](../audit/p11/p11-t37.md) — DONE 2026-11-15: cookie factory harness, PostgreSQL 15 CIDR strip in both `q14` scripts and the dormant `plan_holder_user_id` nullable relaxation; P21-T13's superset made the original guard and parser hunks redundant (accepted `89b4d243`, merged `ed84596b`; PR #490; offline 32 passed + 4 subtests, `test_schema` rebuilt at `p21t13_catalog_storage` with 76 passed; `public` parity unrun — local `public` stays behind head).
- [P11-T38](../audit/p11/p11-t38.md) — DONE 2026-11-18: 94 new secret fingerprints received one reviewed rationale each (287 → 381 entries, zero removals); gate clean at 374 found / 0 secret failures, scanner unchanged. GitGuardian's three flags are SHA-1 of the literal `synthetic`/`offline`/`test` placeholders. Accepted `d40f029b`, merged `02ef1247`; PR #501. Full audit re-scan unrun under host load; self-acceptance with owner sanction.
- [P11-T39](../audit/p11/p11-t39.md) — DONE 2026-11-18: the 2026-11-13 scratch red list was reproduced on a fresh `dev`; Q14 green and dropped, two product failures and two environment gates registered as their own rows. Accepted `2ccc3dca`; review-only PR #502; no schema residue. Self-acceptance with owner sanction.
- P11-T43 — CLOSED 2026-11-18 as resolved by environment: `test_schema` advanced to `p21t14_rate_limits` during the P21-T15/T16 integration, both rate tables present, `tests/knowledge` 372 passed / 2 skipped. No executor work and no drift guard; evidence in [the P11-T39 audit](../audit/p11/p11-t39.md).

- [P11-T40](../audit/p11/p11-t40.md) — DONE 2026-11-18: clean hash-locked tool profile verified; accepted `c8ae9fb0`. Offline parser failures remain tracked by P11-T46.

- [P11-T46](../audit/p11/p11-t46.md) — DONE 2026-11-18: quoted triggers and SQL string-literal guard bodies are compared; offline manifest 163 passed. Accepted `29c8b5fc`.
- [P11-T47](../audit/p11/p11-t47.md) — DONE 2026-11-18: sixteen stale local Markdown targets repointed (archived cards and audit records kept the pre-move depth) and an offline gate added; 462 files / 2373 candidates at 0 errors, offline manifest 164 passed. Accepted `8be650cc`, merged `c48dce66`; no PR.
- [P11-T45](../audit/p11/p11-t45.md) — DONE 2026-11-18: the rotation map now covers every head through `p12t15_policy_audit`, the credential-version guard follows the reviewed successors, and the private-storage test rotates the configured schema instead of hard-coded `test_schema`; offline gate for new heads. Accepted `ddcb3a12` (auditor resolved a manifest conflict, deviation F-1), merged `9ee17d04`; no PR.
- [P11-T42](../audit/p11/p11-t42.md) — DONE 2026-11-18: the preparation pin names the reviewed revision `cd9a9e8b` behind an owner-approved frozen historical tenants DDL (`scripts/migrations/legacy_definitions/budget_fixture_tenants.py`); coherence 17 + coverage 46 green, no assertion relaxed; byte-pin target kept reachable in integration history. Accepted `383109aa`, merged `b501e41f`; no PR — owner integration question offered, recommended local merge auto-adopted on timeout.
- [P11-T44](../audit/p11/p11-t44.md) — DONE 2026-11-18: the 47 inherited formatting failures are fixed (7 stale exceptions revoked, 0 added), the format gate reports 0 and the 156 remaining frozen violations stay protected. Accepted `8a1a05b4`, merged `49b98ea3`; no PR. The ten pre-existing secret candidates moved to P11-T48.
- [P11-T41](../audit/p11/p11-t41.md) — DONE 2026-11-18: the operations admin writer calls the same `resolve_task_plan_create`/`project_task_plan_create` seam as the API, web, CLI and agent writers, with the cron/source/scenario consistency checks and the activation hold preserved; the unchanged five-writer contract passes 7 tests / 19 subtests at the merged revision. Accepted `8390dad9`, merged `c249c2a3`; no PR.
- [P11-T49](../audit/p11/p11-t49.md) — DONE 2026-11-18: the four inbound links left by the P11-T42 archive move are repointed (two archived sibling cards to `p11-t42.md`, two audit-note references to `../../archive/tasks/p11-t42.md`); markdown gate 0 errors / 2 431 candidates, offline lane 169 passed. Accepted `4e4b7147`, merged `42569b7c`; no PR. `scripts.ci.checks` stays red for the unrelated P11-T50 findings.
- [P11-T50](../audit/p11/p11-t50.md) — DONE 2026-11-19: restored the offline static gate by reformatting the P8-T54 audit test and baselining eight reviewed non-secret fingerprints; pinned checks exit 0 and the offline lane reports 169 passed. Accepted `8b93ed1a`, merged `39145110`; no PR.
- [P11-T51](../audit/p11/p11-t51.md) — CLOSED 2026-11-19 without audit (owner decision): the web-suite red inventory was driven to 1269 passed / 0 failed on `c8c547b9` and integrated in merge `cab5516c`; no audit verdict is recorded.
- [P11-T52](../audit/p11/p11-t52.md) — DONE 2026-11-22: the test-schema bootstrap seeds a migrated schema (bootstrap workspace gets its payer, preflight compares column nullability read-only and records the `0155` exception); accepted `4e992df0`. `--reset` still loses the `0156` capability rows — P11-T53.- [P11-T53](../audit/p11/p11-t53.md) — DONE 2026-11-22: `--reset` restores the capability-only catalogue rows from migration `0156`'s own registry (identities, permissions and the workspace grants re-derived from the catalog); accepted `d49bab02`, follow-up test `9316feae`.

- [P11-T54](../audit/p11/p11-t54.md) — DONE 2026-12-16. Compact queue, current gates, separate evidence and repaired links. Accepted and integrated `fa318fc8`.

- [P11-T55](../audit/p11/p11-t55.md) — DONE 2026-12-30. Pytest 9 CI restored, credential rotation/reference seed safeguards completed; PG16.16 24/24; integrated `0c98e63d`.
