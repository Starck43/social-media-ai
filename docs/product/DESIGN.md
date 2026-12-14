# Project architecture

[Task storage and retirement contract](TASK_AUTOMATION.md#target-storage). Build new features on canonical tasks, revision bindings and runs. Keep system schedules and delivery settings separate. Do not introduce AgentTask dependencies.

AI Assistant is a modular Python monolith for authorized collection, evidence-based
analysis and controlled business actions. Social monitoring is its first vertical.
[README](../../README.md) describes the product; [PRODUCT_PLAN](PRODUCT_PLAN.md)
owns future directions and links every [phase plan](../phases/README.md).

## Execution model

The AI chat is the primary user workspace across request, clarification,
preview, execution, status, results and follow-up. Dedicated source, scenario,
task, schedule and digest pages remain directly accessible for setup and
management. The permitted social-task journey is accepted in
[P8-T39](../audit/p8/p8-t39.md). Target entry points, navigation and surface parity
(web, chat/bot, API, CLI, admin) are in [WORKSPACE_UX](WORKSPACE_UX.md); shared web UI
controls and styling rules live in [UI_STYLE_GUIDE](UI_STYLE_GUIDE.md) — including the
confirmation standard (§6: every destructive or costly action confirms through the shared
`ui-confirm` dialog — form submits via `data-confirm`, click-driven actions via the
`uiConfirm` promise — never native `confirm()` or inline bars); future
self-hosted/hybrid deployment guardrails are in [PLATFORM_TOPOLOGY](PLATFORM_TOPOLOGY.md).

Chat / web / API / CLI → permission-scoped services → ORM managers → PostgreSQL.
A single `python -m app.runtime` owns scheduler, worker and messenger listeners;
API/admin may run separately. Jobs carry bounded execution state; external
collection, model calls and delivery remain authorized adapter operations.
PostgreSQL/SQLAlchemy/Alembic own persistence; Celery/Redis and Streamlit are frozen.

| Responsibility | Code entry | Contract (read only when needed) |
| --- | --- | --- |
| Runtime / scheduling / queue | `app/runtime.py`, `app/worker.py`, `app/jobs/`, `app/tasks/` | [AGENT_TASKS_QUEUE](../agent/AGENT_TASKS_QUEUE.md) |
| HTTP / web / admin / CLI | `app/main.py`, `app/api/`, `app/web/`, `app/admin/`, `cli/` | [API](../platform/API.md), [ADMIN](../platform/ADMIN.md), [CLI](../platform/CLI.md) |
| Conversation / tools / memory | `app/agent/` | [AGENT](../agent/AGENT.md) |
| Sources / collection / analysis | `app/services/monitoring/`, `app/services/social/`, `app/services/ai/` | [COLLECTION](../connectors/COLLECTION.md), [AI pipeline](../agent/AI_PIPELINE_AND_PROMPTS.md) |
| Reports / delivery | `app/services/digest/`, `app/services/notifications/`, `app/channels/` | [DIGEST](../business/DIGEST.md), [NOTIFICATIONS](../business/NOTIFICATIONS.md), [CHANNELS](../connectors/CHANNELS.md) |
| Data / access | `app/models/`, `app/schemas/`, `app/services/tenancy/`, `app/core/` | [MODELS](../agent/MODELS.md), [TENANCY](../platform/TENANCY.md) |

The task-plan CREATE core has a [scoped package import contract](PACKAGE_BOUNDARIES.md)
separate from its compatibility/persistence shell. Other aggregates are not assigned
blanket layer rules.

## Task ownership in P22

A local Task owns the work, its participants and its deadline. An optional execution plan binds authorized resources to service or agent steps. Runs own execution outcomes, Jobs own worker attempts, and the relevant workflow owns each approval. External trackers own their issue state. All interfaces call the same permission-scoped commands. Use the [target model](UNIVERSAL_TASKS.md) for design and the [phase cards](../phases/p22-universal-tasks.md) for implementation.

## Development hierarchy

Product direction → numbered phase plan → active task card → accepted audit summary.
[ROADMAP](../../ROADMAP.md) is the short open-work index, not a plan or transcript.
Plans link tasks; cards link parents, related tasks, relevant contracts and checks.
Acceptance replaces a plan's task link with its audit summary. Historical evidence
is lazy-loaded from audits or Git; it never proves behavior at a newer revision.

Scale within the monolith until measured queue age, latency, storage, provider
budgets or isolation requirements justify a change. Record significant changes
in a numbered phase/revised plan; small independent tasks need no invented phase.
The [subsystem index](../DOCS_INDEX.md) routes other contracts, release gates and setup.
