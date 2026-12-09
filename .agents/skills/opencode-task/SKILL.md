---
name: opencode-task
description: "Execute a bounded OpenCode task or coordinate its configured native tester."
---

# OpenCode executor

Declare this skill at session start, then load `task` and follow it as the single
source of truth for claiming, branch/worktree, statuses, evidence and merge rules.
Apply only the deltas below on top of it.

- Delegate bounded research/implementation to `explore`/`general`; use OpenCode V2
  `subagent`, never V1 `task`, and never start the configured tester as the parent
  agent. Test and audit routes are defined in `task` and `test-runner`.
- Tests: load `test-runner`. The configured `build` parent owns preflight and
  cleanup, then dispatches the route's run-only child (`free-pi` → `perch` →
  `tester`/`hy4`). The runner executes only the supplied command and reports
  output; it does not edit source or add tests.
- Preserve evidence, then stop/delete owned child sessions after the dialogue.
  Cleanup failure is housekeeping, not a task blocker.
