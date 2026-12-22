# Shared agent rules

Applies to every local/remote agent, including chat assignments without a skill.
Owner instructions win. A skill selects a role; without one, use general
execution. Project skills in `.agents/skills/` beat generic global skills: a
generic reviewer, test-writer or lifecycle skill never replaces `audit`,
`test-runner` or `task`. Anyone may add a question or TODO to
[ROADMAP](ROADMAP.md). Detailed workflow lives in
[COLLABORATION](docs/process/COLLABORATION.md#quick-router); code and verification conventions
in [ENGINEERING](docs/process/ENGINEERING.md).

## Read once, then lazily

Owner onboarding reads [README](README.md), [DESIGN](docs/product/DESIGN.md) and
this file once. An agent session reads this file, one ROADMAP row and its card;
it opens DESIGN, phases, sibling cards or audit history only for the section the
current step needs — a link is navigation, not an order to load its parents. Read
[tests/AGENTS](tests/AGENTS.md) before test work. Never open a whole process
document when a section anchor is named, and never paste a document tree into a
child prompt: give the path, the exact sections and the one question. Re-read
only what a revision changed. Record documents actually read, never suggested
reading.

**Canonical task storage (P22-T101):** never add new dependencies on legacy `AgentTask`, `agent_tasks`, or `agent_task_sources`; use canonical tables per [TASK_AUTOMATION](docs/product/TASK_AUTOMATION.md#target-storage).

**UI work only:** before changing any `/web` page, CSS, form, control, status
badge, model picker, dialog or sidebar, open [UI_STYLE_GUIDE](docs/product/UI_STYLE_GUIDE.md#quick-router)
and read only the matching anchor (`#css-layers-and-tokens`, `#shared-components`,
`#page-css-rules-and-anti-duplication`, `#shared-component-checklist`). Reuse
shared CSS layers and Jinja macros; document any new shared primitive there
before adding a second local copy. Skip this read for non-UI tasks.

## Work

- Claim first: create the ROADMAP row as IN_PROGRESS with owner, dialogue link and
  card, publish that registry-only claim to `origin/dev`, and work on a task-ID
  branch/worktree ([tasks](docs/process/COLLABORATION.md#tasks)). A
  [small change](docs/process/COLLABORATION.md#tasks) skips row, card and claim.
  Preserve other agents' work; never commit in the owner's primary checkout.
- Ask the owner only on the four triggers — money/certificates/infrastructure, an
  accepted contract, an irreversible merge, subscriber-visible behaviour
  ([questions](docs/process/COLLABORATION.md#owner-questions)). Otherwise decide
  and record doubt, choice and rollback in the card. Never stall a task.
- Simplest working approach; no new dependency or abstraction without a reason.
  Touch only the files the card owns — a needed change elsewhere is recorded there,
  never absorbed silently.
- Derive, don't store: keep conventions, order, gotchas and security limits; point
  to the source of any value a command can reveal.
- Prefer scripts over instructions for deterministic checks; only their output
  enters context. Hand long implementations to a fresh session with plan,
  decisions and next steps.
- Every project follows [Semantic Versioning](https://semver.org/); a release
  updates the version and records its evidence in the card or audit.

## Boundaries

- Registry and evidence: ROADMAP owns open status, `docs/tasks` active detail,
  `docs/phases` stage plans, `docs/audit` accepted results; statuses, evidence and
  acceptance duties follow [COLLABORATION](docs/process/COLLABORATION.md#evidence).
  READY means every required check passed. Never invent checks, approvals, links or
  completion. No self-acceptance — the verdict comes from an independent reviewer.
  Acceptance authorizes merging that exact accepted revision and deleting its
  branch; any other merge or a deferral asks the owner first.
- Database and migrations: resolve the target/schema first, then follow
  [database](docs/process/COLLABORATION.md#database) and
  [migration numbering](docs/process/COLLABORATION.md#migration-numbering-and-parallel-tasks).
  A public apply needs separate authorization.
- Delegation: route bounded work per
  [delegation](docs/process/COLLABORATION.md#delegation) and
  [tests](docs/process/COLLABORATION.md#tests); persist the evidence, then stop
  owned child sessions.
- Closeout: remove own scratch files, stop background processes your session
  started, inventory branches and worktrees, and apply
  [safe cleanup](docs/process/COLLABORATION.md#git-and-cleanup). Cleanup failure
  never reopens accepted work.
- English code/docs, brief Russian reports, Black/isort line 120. Never commit
  secrets, sessions, generated data or `.agents/tmp/`. Keep the archive out of
  context: open `docs/audit/` or `docs/archive/` only through an exact link.

## Output

No preamble: changed files, the check command actually run, its result. Paths,
commands, code and errors exactly and completely; everything else as short
bullets, never restating obvious code. Load one profile per step instead of all:
acceptance → `audit`, tests → `test-runner`, remote/PR → `remote-task`, code
conventions → [ENGINEERING](docs/process/ENGINEERING.md), registry/DB → the
matching COLLABORATION section.
