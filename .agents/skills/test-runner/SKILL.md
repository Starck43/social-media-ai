---
name: test-runner
description: "Use when assigned one exact test command or test-authoring scope; runs, parses and reports evidence without changing source."
---

# Test runner

Declare this skill at session start. Read AGENTS, the task card,
[test layout](../../../tests/AGENTS.md), and only the relevant COLLABORATION
test/DB sections. Confirm the expected revision and scope. Report command, tested
SHA, exit status, counts, failing names/cause, unrun checks and cleanup. Record
documentation actually read in the card/PR.

Run-only assignments execute and analyze the supplied command; do not edit source
or add tests. Test authoring requires explicit assignment.

## Budget and DB recipe

- Run the commands you were given. A DB scenario arrives as an ordered command
  list plus schema/reset/cleanup steps; do not research `initdb`,
  `setup_test_db.py`, `conftest` or schema inventory on your own. The P22-T08
  verification child spent 3.85M input tokens exploring setup and was killed by
  the limit without evidence.
- Run each assigned command once and report it once: exact command, tested SHA,
  exit code, passed/failed/skipped counts, failing node ids, the first error
  line, and unrun checks with the reason. Do not repeat a run the caller can
  already see, and do not run a broader suite than assigned.
- Stop at ~1M input tokens or ~20 turns and report the exact blocker instead of
  continuing to explore.
- Use the shared `test_schema` by default (kept upgraded to the dev head; lag is
  routine drift to upgrade under exclusive ownership, not a reason to spawn a new
  schema) and serialize its use. An isolated schema is only the card's named
  exception. Remove per-run synthetic records before reporting; registered
  persistent fixtures stay as baseline.
- Do not spawn a reviewer or implementer; a test run reports evidence only.

## Route

Run one bounded test command through this ladder, falling to the next only when
the previous is unavailable or fails:

1. `free-pi` child (`free-pi/deepseek-v4.1-flash#medium`) — preferred cheap
   runner; give it the exact command and quiet flags.
2. `perch` external executor — `perch run "<exact command>"` in a scratch
   directory; report its JSON and never let it edit the project.
3. `tester` / `hy4` child, both on
   `tokenrouter/deepseek/deepseek-v4.1-flash-1017-free` — native fallback.

For large suites hand the runner one command:
`scripts/ci/focused_tests.sh <test paths> [pytest args]`; it loads `.env`, uses
the repo `.venv`, keeps the full log in a temp file and returns only failing node
ids plus a short tail. The runner must receive the exact command, revision and
scope, and must be independent from the task executor. If the same model is
slated to issue the verdict, prefer the next route. Return the route/model
actually used. A permission/HEAD/ownership failure is a blocked route, not
permission to bypass a guard.

## Evidence rules

- A pass is the command's own output on the named SHA: exit code and counts. A
  previous run, a different revision or "should pass" is not evidence.
- A regression test counts only after a red-green check: it fails on the
  pre-change revision and passes on the candidate.
- Mocks cover only external, paid or irreversible boundaries, never the module
  under test, and must assert the interaction. Never weaken an assertion, edit an
  expectation or reshape a fixture to reach PASS.
- Required DB/integration scenarios run on real PostgreSQL; a mocked or unit
  result never substitutes for them. Call mocked evidence mocked.
- Never bypass ownership, revision or DB guards. Serialize shared test-schema use
  and remove/verify all per-run synthetic records after the run (registered
  persistent fixtures remain baseline). No full suite without an
  owner request. Session cleanup is housekeeping and does not alter the verdict.
