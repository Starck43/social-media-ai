# Shared agent rules

These rules apply to every local/remote agent, including chat assignments without
a skill. Owner instructions take precedence. A skill selects a role; without one,
use general execution. Project skills in `.agents/skills/` win over generic
global skills: a generic reviewer, test-writer or lifecycle skill never replaces
`audit`, `test-runner` or `task`. Anyone may add a question or TODO to
[ROADMAP](ROADMAP.md).

## Read once, then lazily

Owner onboarding reads [README](README.md), [DESIGN](docs/product/DESIGN.md) and
this file once. An agent session reads this file, then one ROADMAP row and its
task card; it opens README/DESIGN only when the card's subsystem needs them.
Load only relevant linked sections. A link is navigation, not an instruction to
recursively load parent phases, PRODUCT_PLAN, related cards or audit history. If
assigned an ID, read only its queue row; scan the queue only to choose work or
coordinate ownership. For predecessors inspect their current row and just the
specific delivered contract needed. Reuse already-loaded unchanged rules within a
session; refresh source and changed sections after a revision change. Record
documents actually read and checks in the card/PR. Shared
[skills and prompt examples](docs/process/PROMPT_EXAMPLES.md) select execution/audit roles.

Never load a whole process document when its section anchor is named, and never
paste a document tree into a child prompt: hand it the path, the exact sections
and the one question. That is the difference between a cheap child and a second
main session.

For structural changes, keep move-only and behavior edits separate, preserve
compatibility until consumers migrate, and define a safe rollback. Task cards
carry only task-specific additions, not copies of these common rules.

## Working principles

- Simplicity over cleverness; concise reporting without restating what the commit,
  card or PR already carries.
- **Ask the owner when a decision hits one of four triggers** (procedure and
  question format in [owner questions](docs/process/COLLABORATION.md#owner-questions)):
  it changes money, certificates or infrastructure; it alters an already accepted
  contract; it is irreversible once merged (migrations, deletions, public API);
  or it changes what a subscriber sees. Everything else is the executor's call -
  choose the reasonable default, record the doubt, the choice and its rollback in
  the task card, and continue. Never stall a task for an owner answer.
- Derive, don't store: a stale fact is worse than an absent one. Keep conventions,
  workflow order, gotchas and security constraints; never record values one
  command reveals (versions, listings, counts, current metrics) — store the pointer
  to their source instead.
- Prefer scripts over instructions for deterministic checks; only their output
  enters context. Hand long implementations to a fresh session with plan,
  decisions and next steps. Record actual documents read, never suggested reading.
- All projects follow [Semantic Versioning](https://semver.org/); a release updates
  the package version and records its evidence in the task card or audit.

## Mandatory boundaries

- Before task edits, claim/create its unique ID, status, owner, dialogue and card
  link in ROADMAP; a [small change](docs/process/COLLABORATION.md#tasks) skips the
  row and card. Publish scoped registry changes to `origin/dev` and reconcile
  local `dev`; follow [claim synchronization](docs/process/COLLABORATION.md#tasks).
  Work on a dedicated task-ID branch/worktree; preserve other agents' work.
- ROADMAP owns open status; `docs/tasks` owns active detail; `docs/phases` owns
  stage plans; `docs/audit` owns accepted results and detailed failures. Use
  [lifecycle and evidence rules](docs/process/COLLABORATION.md#acceptance). Never invent
  checks, approvals, dialogue links or completion. READY requires required checks
  PASS. A successful audit acceptance also authorizes merging that exact accepted
  revision into `dev` and deleting its branch, unless the target or a finding
  fails ([acceptance rules](docs/process/COLLABORATION.md#acceptance)). Any other merge or
  deferral still needs the owner's choice; preserve the branch/PR until then.
  BLOCKED concerns
  the solution/acceptance, never a decision wait or housekeeping. Open row
  statuses: TODO, IN_PROGRESS, READY, BLOCKED, DEFERRED — DONE is not a row
  status; acceptance removes the row. DEFERRED is only an explicit owner choice,
  recorded with reason and resume branch/PR; postponement is never BLOCKED.
  Transition rules: [state machine](docs/process/COLLABORATION.md#state-machine).
- Resolve DB target/schema before access. Test-schema setup/migrations are allowed;
  serialize shared DB work and remove/verify all synthetic records afterward.
  Public test records require explicit Superuser approval. Public migrations need
  full test-schema validation and separate apply authorization. Alembic only;
  [database safeguards](docs/process/COLLABORATION.md#database) apply after failed runs too.
- Migrations are numbered at merge, not in advance: write a placeholder revision,
  point `down_revision` at the live `dev` head, and let the integrator assign the
  number ([rules](docs/process/COLLABORATION.md#migration-numbering-and-parallel-tasks)).
  Run the cycle once on the task's own isolated schema; a renumber that changes no
  DDL needs only the head check, and a green isolated cycle is already the
  `test_schema` precondition for a public apply.
- Reuse ORM managers/services and transactions. Fail closed; recheck tenant/actor
  rights at execution. Preserve confirmation/dry-run, payer/usage evidence and
  secrets. Mock only external, paid or irreversible boundaries — never the module
  under test — and make each mock assert the interaction it replaces. Never reshape
  a fixture, expectation or scenario to match the implementation.
- One `python -m app.runtime` owner; Celery/Redis and Streamlit stay frozen.
  Registry-only publication above does not authorize code pushes, force-push,
  deployment, production mutation or publication of unrelated local commits.
- Any configured lane may dispatch third-party agents when its adapter supports
  them; the role skill defines the order. A native `tester` runs one exact test
  command (`free-pi` next), a native `explore`/`general` child handles bounded
  research, Perch a self-contained agentic job, and audit follows `perch` →
  `free-pi` → native `auditor`. Preserve
  handoff evidence in the task card/PR; `.agents/tmp` and `/tmp` are scratch,
  never portable evidence. Acceptance authorizes the merge it covers; any other
  merge or deferral asks the owner first and preserves the resume branch/PR.
  Then stop/delete owned child sessions. Unsupported
  cleanup is reported separately. Remote coordination uses PR comments; PR body
  carries solution/evidence and direct repository/task links.
- Read [tests/AGENTS](tests/AGENTS.md) before test work. Run focused required checks;
  full suites require explicit owner request. Routine docs review needs no pytest.
- At closeout remove own temporary files; inventory worktrees and branches
  (`git branch --no-merged origin/dev`) and apply
  [safe cleanup](docs/process/COLLABORATION.md#git-and-cleanup). The auditor merges the
  accepted revision, deletes its merged branch and verifies integration; the
  executor removes only other integrated branches/worktrees it created. Preserve
  dirty/active/foreign/unclear work and unmerged
  commits; delete branches only after verified integration. Report retained paths
  and next action. Cleanup failure cannot reopen an accepted task.
- English code/docs; brief Russian reports; Black/isort line 120. Never commit
  secrets, sessions, generated data or `.agents/tmp/`. Provider adapters in
  `.codex/`, `.opencode/`, `.kilo/`, `.perch/` are local ignored configuration.
