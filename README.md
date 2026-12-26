# AI Assistant

[Task storage and retirement contract](docs/product/TASK_AUTOMATION.md#target-storage). Build new features on canonical tasks, revision bindings and runs. Keep system schedules and delivery settings separate. Do not introduce AgentTask dependencies.

An extensible assistant for evidence-backed research and controlled business
workflows. Social-media monitoring is the first domain: authorized VK/Telegram
collection, scenario-based analysis, scheduled jobs, digests and Telegram/MAX/web
chat. Product direction makes the AI chat the primary workspace for clarifying
requests, previewing and launching work, checking progress/results and following
up; the permitted social-task journey is accepted in [P8-T39](docs/audit/p8/p8-t39.md).
Dedicated source, scenario, task, schedule and digest pages remain directly
accessible for setup and management. The planned [P22 task model](docs/product/UNIVERSAL_TASKS.md)
gives personal, team and automated work one identity. The existing task hub is the migration baseline.
For navigation see [workspace design](docs/product/WORKSPACE_UX.md). Managed,
self-hosted and hybrid core/data-node deployments, own models and a desktop client
are future directions ([topology](docs/product/PLATFORM_TOPOLOGY.md)), not shipped features.
MAX transport does not imply MAX collection;
planned integrations are not shipped features. Source integration alone does
not certify production readiness.

The application is a Python modular monolith: FastAPI, SQLAlchemy, Alembic and
PostgreSQL. `python -m app.runtime` owns scheduler, worker and messenger listeners;
API/admin may run separately. Do not start duplicate runtime owners.

## Development hierarchy

[Architecture](docs/product/DESIGN.md) → [product directions](docs/product/PRODUCT_PLAN.md) →
[numbered phases](docs/phases/README.md) → [ROADMAP](ROADMAP.md) → one active
`docs/tasks/<id>.md` → accepted `docs/audit/<phase>/<id>.md`.
This hierarchy defines ownership, not a mandatory reading chain; follow AGENTS'
lazy task-reading rule rather than loading every ancestor.

**Owner first session:** README, [DESIGN](docs/product/DESIGN.md), [AGENTS](AGENTS.md).
**Agent session:** AGENTS, one queue row/card and its selected skill; then only
relevant links.
[Prompt examples](docs/process/PROMPT_EXAMPLES.md) cover local/remote work and PR audit.
[Subsystem index](docs/DOCS_INDEX.md) routes API, models, setup and release gates.

## Run locally

Python 3.14+, PostgreSQL 14+, a private `.env` and configured encryption keys are
required. Use [CONFIGURATION](docs/platform/CONFIGURATION.md) for settings and
[DEPLOYMENT](docs/platform/DEPLOYMENT.md) for supported setup/migrations/runtime commands.
Configure providers/models through the supported admin interfaces; external
publication remains gated. Never infer permission to change a public/production
schema from a quick-start command; follow [database policy](docs/process/COLLABORATION.md#database).

## Offline verification

Python **3.14** is the minimum supported baseline. The [offline CI profile](.ci/README.md)
installs only hash-locked tools and runs a reviewed no-DB subset, syntax/import
boundaries, an AST-only Alembic graph check and formatting/secret baselines. It
does not load project DB fixtures or certify DB/runtime/provider behavior.

## Package and configuration contract

Use the [generated runtime/optional/dev profiles](requirements/README.md), not
hand-edited parallel dependency lists. `pyproject.toml` declares direct
requirements; the compiler produces pinned transitive exports. The package/API
version comes from `app/version.py`; no repository/DB identifier is renamed.

Existing flat environment keys/defaults remain supported. `Settings.database`,
`.security`, `.collection` and `.llm` expose frozen subsystem snapshots from the
resolved settings object, with no second environment reader. See
[configuration precedence and safe diagnostics](docs/platform/CONFIGURATION.md#configuration-precedence).


Migration 0165 removed `Platform.params`: VK/Telegram API endpoints and defaults
live in the code-owned connector catalog (`app/integrations/catalog`), while
`platforms` rows control platform availability and public `base_url`. Legacy
endpoint/version environment keys are one-time migration inputs, not runtime
overrides (only `VK_REDIRECT_URI` remains a runtime override); see
[shared platform configuration](docs/platform/CONFIGURATION.md#shared-platform-configuration).
