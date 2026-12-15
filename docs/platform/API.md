# API Reference

[Generated OpenAPI route index](../generated/api-routes.md) covers schema-visible
metadata only; the policies and examples below remain handwritten.
P11-T08's [public route, compatibility, bounds and admission inventory](../archive/api-route-contract.md)
records the mounted auth groups and known migration constraints.

FastAPI application exposes REST endpoints under `/api/v1` and the sqladmin
panel under `/admin`. Workspace data endpoints require an access Bearer JWT
and an active web membership. Token acquisition, registration and the signed-state
OAuth callback have the explicit exceptions listed below.

## Personal connector account reuse (P12-T14 draft)

See [personal account reuse](../connectors/CONNECTOR_ACCOUNT_REUSE.md#draft-machine-api) for
Bearer-authenticated `/api/v1/connector-accounts` list/attach/local-detach/global-local-revoke
operations, revision/ownership rules and delivery limits. These routes reuse only
an already recorded same-user Telegram authorization. New `/telegram/login` routes
add bounded phone/code/2FA login with encrypted attempts; they never accept a raw
StringSession or caller-supplied owner/tenant/application key. The legacy
`/api/v1/credentials/login` now returns a fixed `409 workspace_telegram_authorization_not_available` rather than invoking
terminal input from HTTP. Clients must handle this unsupported state; the new
login/account-picker web UI, recovery and collector grant resolution remain
outstanding. A separate personal metadata/local-revoke web page is available. A 200 login response is metadata: check `state`, not just HTTP status.
The new API does not automatically attach accounts on workspace creation/join.

Account self-service exceptions: `GET /api/v1/connector-accounts/personal` lists
only the caller's Telegram authorization metadata (including unusable/revoked
identities); `POST /api/v1/connector-accounts/{authorization_id}/revoke` withdraws
only their own authorization everywhere, with strict `expected_revision`. Both
require an active access Bearer JWT but no workspace/membership; tenant headers
are ignored, not elevated. The existing revoke path/body/response remain, but it
now survives lost memberships/suspended workspaces. It atomically clears local
ciphertext and invalidates own grants, not provider sessions, and needs no key or
provider call. All other connector-account routes remain workspace-scoped.
There is no anonymous/cookie-auth exception for these API routes or broad prefix bypass.
Reauthorization and the complete web journey remain open.

The separate browser-session `GET /app/settings/telegram-accounts` and confirmed
CSRF `POST /app/settings/telegram-accounts/{id}/revoke` require no workspace.
The POST accepts only `_csrf`, `expected_revision`, and `confirm=revoke-local`;
its token is bound to the session, actor and page. The exact-path exception does
not cover login or workspace operations. These no-store responses expose metadata
only; local revoke is not remote Telegram logout and does not touch the legacy
vault. See [web scope and limitations](../connectors/CONNECTOR_ACCOUNT_REUSE.md#personal-web-metadata-and-local-revoke-partial).

The connector-account OpenAPI now publishes explicit metadata-only response
shapes and fixed error envelopes. Unlisted internal fields are filtered; an
invalid service projection produces fixed `500 account_response_unavailable`.
Existing success keys, nullable IDs and ISO datetime offsets are preserved.
Legacy login is declared deprecated with its actual 409 response, not a phantom
200 credential result. See the [response/client contract](../connectors/CONNECTOR_ACCOUNT_REUSE.md#response-contract-and-client-migration).
These fake-service contract checks are only a partial compatibility gate, not
proof that real clients, migrations or database transactions have been validated.

## Base URL

```
http://localhost:8000/api/v1
```

## Authentication

`ApiScopeMiddleware.PUBLIC_API_PATHS` exempts `/api/v1/auth/login`,
`/api/v1/auth/register`, `/api/v1/auth/refresh-token`, `/api/v1/health` and
`/api/v1/social/callback` from access-token/workspace middleware. Refresh still
requires a valid **refresh** Bearer token; OAuth callback validates signed state.
The root `/livez`, `/readyz`, `/health` and `/runtimez` probes are outside `/api/*`.

### Login

Get access + refresh token pair.

```
POST /api/v1/auth/login
Content-Type: application/x-www-form-urlencoded

username=<username_or_email>&password=<password>
```

**Response** `200 OK`:
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIs...",
  "refresh_token": "eyJhbGciOiJIUzI1NiIs...",
  "token_type": "bearer",
  "expires_at": 1735689600
}
```

Failed attempts count into the shared login budget
([ADMIN](ADMIN.md#sessions-csrf-and-verification-contract)): an unknown
account, a wrong password, an inactive account and a locked budget all answer
`400` with the same generic detail.

### Refresh Token

Get a new access token using a refresh token.

```
POST /api/v1/auth/refresh-token
Authorization: Bearer <refresh_token>
```

**Response** `200 OK`:
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIs...",
  "token_type": "bearer",
  "expires_at": 1735689600
}
```

### Register

Create a new user.

```
POST /api/v1/auth/register
Content-Type: application/json

{
  "username": "johndoe",
  "email": "johndoe@example.com",
  "password": "strongpassword123"
}
```

**Response** `200 OK`: same token-pair shape as login. Only username, email
and password are accepted. Extra privilege/state keys (`role_id`, `is_superuser`,
`is_active`) are ignored; the server assigns active, non-superuser and the Viewer
platform role ([PR #165](https://github.com/Starck43/social-media-ai/pull/165)).
Registration does not create a workspace/web membership, unlike `/app/register`;
a new API-only account cannot use workspace data endpoints until a membership exists.

**Errors:**
- `400` — Username or email already registered.

---

## Authorization

Authentication answers *who* is calling; authorization answers *what they may
do*. They are separate layers, and every surface uses the same two:

| Surface | Authentication | Rights |
|---|---|---|
| `/api/*` | bearer JWT (`ApiScopeMiddleware`) | per-endpoint: `require_model_perm` (model rights) and `require_platform_role` (role ladder); most write endpoints and many read endpoints declare model rights |
| `/app/*` | web session (`TenantUIMiddleware`) | active membership plus effective model/action rights (`WebPerms`, `guard_web`); hidden controls do not replace server checks |
| `/admin/*` | admin backend | per-model rights, Django-style (`docs/platform/ADMIN.md`) |
| CLI | none (developer tool) | runs with the tenant guard off; `--tenant` picks a workspace |

### Workspace selection

Workspace-data `/api/*` requests run inside one workspace, resolved from the
caller's `tenant_users` membership and never from the request body. Personal
account and the 0109 personal LLM catalog routes below are explicit exceptions:

- unauthenticated → `401`;
- `X-Tenant-Id` / `X-Tenant-Slug` *select* among the caller's own workspaces, so
  a workspace they are not a member of is `403`, never honoured;
- data access goes through `BaseManager`, so every SELECT is filtered to that
  workspace — a foreign id reads as "not found", not as a leak.

### Rights

For ordinary workspace-scoped models, a non-owner member uses the **active
membership role**, not the account platform role. Global models/admin and the
platform-role ladder use `users.role_id`; owner and operator overrides remain
explicit and bounded. Both role matrices read `role_permission` → `permissions`:

```python
require_model_perm("source", ActionType.CREATE)
```

means "this role may create sources", checked against
`permissions.model_type_id` + `action_type`; a permission's three-part codename
is derived from its stable resource key. Workspace calls use explicit membership
presets without platform fallback. Operator APIs (`/users` except `/users/me`,
`/users/roles`) require active platform operator/admin entry plus their
route-specific action checks. Personal `/users/me`, `/auth/change-password`,
`/llm/llm-providers` and `/llm/llm-models` (including numeric-ID subpaths) require
active authentication without workspace membership. In the integrated 0109 personal-catalog contract,
LLM self-service is owner-scoped, not gated by operator/admin entry. The namespace
is `/api/v1/llm/llm-*`, not `/api/v1/llm-*`; unrelated prefixes are not exempt.

`member_decision()` selects the workspace-role answer when applicable; otherwise
`User.has_perm_for()` supplies platform model/action rights. SQLAdmin is a global
platform console, not the active dashboard workspace. See
`docs/platform/ADMIN.md` for the console's mapping of these rights onto buttons, and
`docs/platform/TENANCY.md` for how the workspace itself is resolved.

### Permission matrix by endpoint

| Endpoint group | Model | Actions |
|---|---|---|
| `GET /users` | — | `require_platform_role(ADMIN)` |
| `PUT/DELETE /users/{id}`, `POST /users/{id}/change-password` | `user` | `UPDATE` / `DELETE` / `UPDATE` |
| `GET /users/me` | — | authenticated only |
| `GET/POST/PUT/DELETE /ai/scenarios` | `agentscenario` | `VIEW` / `CREATE` / `UPDATE` / `DELETE` |
| `GET/POST/DELETE /notifications`, `POST /notifications/{id}/mark-read`, `POST /notifications/mark-all-read`, `POST /notifications/cleanup` | `notification` | `VIEW` / `CREATE` / `DELETE` / `UPDATE` / `UPDATE` / `DELETE` |
| `POST /monitoring/collect/{source,platform}`, `GET /monitoring/analytics/source/{id}` | `source` | `UPDATE` / `VIEW` |
| `GET/POST/PATCH/DELETE /sources` | `source` | `VIEW` / `CREATE` / `UPDATE` / `DELETE` |
| `GET/POST/PATCH/DELETE /tasks`, `PATCH /tasks/{id}/pause`, `POST /tasks/{id,run,run}` | `agenttask` | `VIEW` / `CREATE` / `UPDATE` / `DELETE` / `UPDATE` / `UPDATE` / `UPDATE` |
| `GET/PATCH/POST/POST/GET /credentials`, `POST /credentials/login`, `POST /credentials/oauth` | `credential` | `VIEW` / `UPDATE` / `CONFIGURE` / `CONFIGURE` / `VIEW` |
| `GET list/detail, POST, PATCH, DELETE /llm/llm-providers` | `llmprovider` | Active-user personal self-service for these actions, owner-filtered (integrated 0109 personal-catalog contract) |
| `GET list/detail, POST, PATCH, DELETE /llm/llm-models` | `llmmodel` | Active-user personal self-service for these actions, owner-filtered (integrated 0109 personal-catalog contract) |
| Dashboard endpoints | `source` / `aianalytics` / `notification` | per-endpoint |

---

## Health

```
GET /api/v1/health
```

**Response** `200 OK`:
```json
{
  "status": "ok",
  "database": "connected"
}
```

No authentication required. This legacy probe bounds its ORM read to two seconds
and returns HTTP 500 with `{"detail": "Database connection error"}` for DB
errors and timeouts, never the internal exception or DSN. Cancellation propagates;
the timeout assumes a cooperative async driver, not a hard wall-clock deadline
for blocking or cancellation-suppressing code.

The hidden `GET /api/v1/test-db` probe keeps its Bearer authentication dependency
and successful `{"database": "connected", "permissions": <count>}` contract,
including zero counts. It uses the same bounded, generic HTTP 500 failure.
`/api/v1/test-auth` and all existing router auth dependencies are unchanged.

Do not use these legacy probes as the production readiness contract: root
`/readyz` and `/health` retain generic 200/503 responses with a two-second DB
probe; `/livez` never queries the DB. `/runtimez` is a separate opt-in same-host
runtime-presence signal (200 only for a fresh running heartbeat and held local
owner lock; otherwise 503). It does not query the DB or assert scheduler/worker/
listener progress. No-store responses contain only redacted infrastructure
observation fields. See [runtime observation configuration](CONFIGURATION.md#optional-same-host-runtime-observation)
and [probe interpretation](DEPLOYMENT.md#2-interpret-the-http-probes-correctly).
See [isolated verification and acceptance handoff](../audit/shared/legacy-api-db-probes.md)
for exact source revisions, commands and the remaining real-environment checks.

---

## Users

**Public response contract:** list, `GET/PUT /users/me`, profile update and
platform-role update handlers use the existing hash-free `UserInDB` response
schema. Profiles expose only `id`, `username`, `email`, `is_active`, `created_at`
and `updated_at`; password/hash fields and role/privilege attributes from the
returned object are not serialized or included in response OpenAPI schemas.
The response projection does not grant or revoke authority: `/me` keeps its
identity dependency, operator routes keep their existing model-action or
platform-admin guards, and manager authorization remains unchanged.

The runtime schema fix is already present in `eb6cad6`; the bounded
[HTTP/OpenAPI verification](../audit/shared/http-user-response-privacy.md) adds
isolated router tests with explicit identity/storage doubles. Owner integration
acceptance at PR source `987796aa` additionally exercised the full application
OpenAPI and real ASGI/JWT/middleware/ORM list, me and profile routes: 2 passed,
including hash-free responses and preserved authorization. See the
[attributed integration evidence](https://github.com/Starck43/social-media-ai/pull/227#issuecomment-6300278265).
The list request selected its synthetic record by the real skip/limit manager
page. Existing legacy rows with invalid email strings still make an unbounded
default page fail response validation; those rows are outside this response
privacy acceptance. Historical privilege-update notes below are not P10-T03
acceptance. Never copy real hashes into reports or logs.

### List Users

```
GET /api/v1/users?skip=0&limit=100
Authorization: Bearer <token>
```

**Query params:**
| Param | Type | Default | Max | Description |
|---|---|---|---|---|
| `skip` | int | 0 | — | Records to skip |
| `limit` | int | 100 | 100 | Max records |

**Response** `200 OK`:
```json
[
  {
    "id": 1,
    "username": "admin",
    "email": "admin@example.com",
    "is_active": true,
    "created_at": "2025-01-01T00:00:00",
    "updated_at": "2025-01-01T00:00:00"
  }
]
```

**Permissions:** `require_platform_role(ADMIN)`

### Get Current User

```
GET /api/v1/users/me
Authorization: Bearer <token>
```

**Response** `200 OK`: same shape as list items.

### Update User

```
PUT /api/v1/users/{user_id}
Authorization: Bearer <token>
Content-Type: application/json

{
  "username": "newname",
  "email": "new@example.com",
  "is_active": true
}
```

**Permissions:** `user.update`

The endpoint and `UserManager.update_user` permit another target only when
`current_user.is_superuser` is true; an ADMIN-role account without that flag is
limited to itself despite `user.update`. `UserUpdate` still accepts `is_active`
and `is_superuser`, and the self-update path forwards them without a separate
privilege-field gate. This is an open escalation finding for an account holding
`user.update`, not authority for an ordinary Viewer and not fixed by the
registration-only protection in PR #165.

### Delete User

```
DELETE /api/v1/users/{user_id}
Authorization: Bearer <token>
```

**Response** `204 No Content`.

**Permissions:** `user.delete`

### Change Password

```
POST /api/v1/users/{user_id}/change-password
Authorization: Bearer <token>
Content-Type: application/json

{
  "current_password": "oldPass123",
  "new_password": "newSecurePass123"
}
```

**Response** `200 OK`:
```json
{
  "detail": "Password updated successfully"
}
```

**Permissions:** `user.update`

**Validation:** new password must be ≥8 chars, contain uppercase, lowercase, digit.

---

## Roles & Permissions

### List Roles

```
GET /api/v1/users/roles/
Authorization: Bearer <token>
```

**Response** `200 OK` (paginated):
```json
{
  "items": [
    {
      "id": 1,
      "name": "admin",
      "permissions": [
        {"id": 1, "codename": "add_user", "name": "Can add user"}
      ]
    }
  ],
  "total": 5,
  "page": 1,
  "pages": 1
}
```

### Get Role

```
GET /api/v1/users/roles/{role_name}
Authorization: Bearer <token>
```

### Update Role Permissions

```
PUT /api/v1/users/roles/{role_name}/permissions
Authorization: Bearer <token>
Content-Type: application/json

{
  "permissions": ["add_user", "change_user", "delete_user"],
  "strategy": "replace"
}
```

**Strategies:**
| Strategy | Behavior |
|---|---|
| `replace` | Replace all permissions with the new list |
| `merge` | Add new permissions, keep existing |
| `synchronize` | Add new, remove those not in the list |
| `update_actions` | Update actions for the same tables |

**Response** `200 OK`:
```json
{
  "message": "Permissions updated successfully",
  "role": { ... },
  "changes": {
    "added": ["add_user"],
    "removed": [],
    "updated": [],
    "unchanged": ["change_user"]
  }
}
```

---

## Monitoring

All monitoring endpoints require authentication and run collection in
background tasks.

### Collect from Source

```
POST /api/v1/monitoring/collect/source
Authorization: Bearer <token>
Content-Type: application/json

{
  "source_id": 1,
  "content_type": "posts",
  "analyze": true
}
```

**Response** `200 OK`:
```json
{
  "status": "started",
  "source_id": 1,
  "message": "Content collection started in background"
}
```

**Permissions:** `source.update`

### Collect from Platform

```
POST /api/v1/monitoring/collect/platform
Authorization: Bearer <token>
Content-Type: application/json

{
  "platform_id": 1,
  "source_types": ["GROUP", "CHANNEL"],
  "analyze": true
}
```

**Permissions:** `source.update`

### Collect Monitored Users — removed

`POST /api/v1/monitoring/collect/monitored` no longer exists. It collected
"monitored users" of a source, replacing that source's own wall and requiring a
separate `USER` source per person. A task's `tracked_users` selection over the
task's sources replaces it ([task selection](../connectors/COLLECTION.md#task-selection-contract)); author
selection is not a collection endpoint.

### Get Source Analytics

```
GET /api/v1/monitoring/analytics/source/{source_id}
Authorization: Bearer <token>
```

**Permissions:** `source.view`

**Response** `200 OK`:
```json
{
  "source_id": 1,
  "source_name": "My VK Group",
  "analytics": [
    {
      "id": 42,
      "analysis_date": "2025-10-15",
      "period_type": "DAY",
      "topic_chain_id": "chain-abc",
      "llm_model": "gpt-4o-mini",
      "summary_data": { "sentiment_score": 0.75, ... },
      "created_at": "2025-10-15T10:00:00"
    }
  ]
}
```

---

## AI Scenarios

Bot scenarios define how AI analyzes content from sources.

### Create Scenario

```
POST /api/v1/ai/scenarios
Authorization: Bearer <token>
Content-Type: application/json

{
  "name": "Sentiment Monitoring",
  "description": "Track customer sentiment",
  "analysis_types": ["sentiment", "keywords"],
  "content_types": ["posts", "comments"],
  "scope": {
    "sentiment_config": {
      "categories": ["positive", "negative", "neutral"]
    }
  },
  "base_prompt": "Analyze sentiment: {content}",
  "media_overrides": {"image": "Describe this image", "video": "Summarize this video"},
  "summary_prompt": "Create a unified summary from all analyses",
  "analysis_types": ["sentiment", "keywords", "topics"],
  "content_types": ["posts", "comments"],
  "is_active": true,
  "max_tokens": 2048
}
```

**Response** `201 Created`: `ScenarioResponse` object.

**Permissions:** `agentscenario.create`

### List Scenarios

```
GET /api/v1/ai/scenarios?is_active=true
Authorization: Bearer <token>
```

**Query params:**
| Param | Type | Description |
|---|---|---|
| `is_active` | bool | Filter: `true` / `false` / omit for all |

**Permissions:** `agentscenario.view`

### Get Scenario

```
GET /api/v1/ai/scenarios/{scenario_id}
Authorization: Bearer <token>
```

**Permissions:** `agentscenario.view`

### Update Scenario

```
PUT /api/v1/ai/scenarios/{scenario_id}
Authorization: Bearer <token>
Content-Type: application/json

{
  "analysis_types": ["sentiment", "keywords", "topics"],
  "scope": {
    "topics_config": {"max_topics": 10}
  }
}
```

All fields are optional (partial update).

**Permissions:** `agentscenario.update`

### Delete Scenario

```
DELETE /api/v1/ai/scenarios/{scenario_id}
Authorization: Bearer <token>
```

**Permissions:** `agentscenario.delete`

A scenario is not owned by sources — a source does not carry a
scenario (the scenario belongs to the task). Tasks referencing the scenario
keep the FK with `ondelete=SET NULL` and fall back to the workspace default.

---

## Notifications

Authenticated global User inbox (P4-T02/P10-T27, PR #246 integrated), independent
of `X-Tenant-ID`. An operator cannot select another user's inbox. Canonical
prefix: `/api/v1/notifications`; the old doubled `/notifications/notifications`
paths remain hidden compatibility aliases with the **same personal semantics**.

| Method / suffix | Behavior |
| --- | --- |
| GET empty suffix | Personal list; `is_read`, `notification_type` (enum name or db value), timezone-aware `since`, `limit` 1–100 and `offset` |
| GET `/stats` | SQL counts grouped by type/read state for owned receipts with an active origin membership; excludes expired/dismissed/snoozed entries |
| GET `/{id}` | One owned, currently authorized notification; hidden/foreign IDs return 404 |
| POST `/{id}/mark-read` | Idempotently reads only the caller's receipt |
| POST `/mark-all-read` | Reads the authorized candidate window, at most 100; response includes `windowed: true` |
| DELETE `/{id}` | Dismisses only the caller's receipt, not the shared event |
| POST `/cleanup?days=30` | Removes only caller-owned receipts read longer than `days` ago (1–365) |
| POST empty suffix | Existing active-workspace `notification.create` permission required; creates **only for the authenticated user**, no recipient ID/transport override accepted |

Personal reads/acknowledgements need authentication, not another workspace's
notification.view/update grant. Linked objects still require current destination
membership and model permission. Counts are owned active-origin receipt totals;
the bell count is the smaller authorized/deduplicated display window.

Response fields retain id/title/message/type/is_read/entity/created_at and add
`origin_workspace_id`, `severity`, and a user-bound expiring `destination` link.
`is_read` is projected from the caller's receipt, never Notification.is_read.
Type statistics use enum names such as REPORT_READY/API_ERROR. Personal API
responses are no-store. See [personal inbox and navigation](../business/NOTIFICATIONS.md).

Create body (title max 200, message max 4000; unknown fields rejected):

```json
{"title":"Report ready","message":"Open the result","notification_type":"REPORT_READY","severity":"info","related_entity_type":"task","related_entity_id":3}
```

Web: GET `/app/notifications` is the personal bell snapshot; GET
`/app/notifications/inbox` is the paginated personal page. CSRF POST
`/app/notifications/open/{id}` switches to the server-validated origin workspace
and redirects to its object. A signed `destination` link permits immediate
navigation after reauthorization; a plain unsigned GET requires the open button.
Neither navigating nor reading approves or executes a business action.

### Incomplete-delivery signal (P8-T11)

The personal bell also contains a read-time `kind: delivery` aggregate per
authorized workspace, with no Notification/receipt creation or acknowledgement.
Owner/admin see workspace DigestRun evidence, plus digest Job evidence only with
`job.view`. Other roles see **only** digest Jobs with their trusted
`initiated_by_user_id`; scheduled/unattributed and other users' Jobs are excluded.
Both paths require active web membership and fresh `digestrun.view`; platform
operator privileges do not widen the signal.

Sources are existing DigestRun status/validated delivery ledger and committed
digest Job outcomes: failed/partial/blocked delivery → undelivered;
uncertain/unknown ledger or attempt-budget stop → unconfirmed; pending Job with
an error and a positive attempt count → retrying; outcome-unconfirmed failed
Job → quarantined. Deliberate cancellations are excluded. No provider probing,
send/retry, queue transition or new delivery semantics are introduced.

The window is seven days by `created_at`, newest first, at most 200 candidates
per source and 20 displayed samples per source. Overflow is explicitly incomplete
(counts are lower bounds). Counts are evidence records, **not unique sends**:
Job and DigestRun can describe the same delivery. A later done Job for the same
schedule is not sufficient evidence to hide an earlier failure. Current row
state is re-read; evidence also ages out of the window.

Only counts, row IDs, period/attempt counters, safe status labels and timestamps
are projected. Destination/chat identifiers, content, provider errors and payload
are not returned. A source failure is reported as unavailable, not zero problems.
Existing personal display preference `tasks` controls delivery signals;
mandatory personal notifications remain visible. This is not role configuration.

GET `/app/notifications/delivery/{workspace_id}` freshly authorizes and either
redirects within the current workspace or shows a POST confirmation; GET does
not switch workspace. CSRF POST to the same route rechecks membership/grants,
switches to that workspace and redirects to `/app/digests#delivery`. Both are
no-store. Foreign/revoked workspace IDs are rejected. The read-only delivery
panel on `/app/digests` uses the same scope and displays unavailable/empty/bounded
states; it does not expose other users' personal notifications.

## Dashboard

### Web home overview

`GET /app/` is a compact read-only overview, not the machine dashboard below.
The merged cleanup removes KPI/aggregation cards, quick commands, analytical
sidebar and inline task execution. It shows up to five permitted analysis cards,
three recent task summaries, one conditional setup step and a chat entry.
Analysis/task loading requires the effective aianalytics.view / agenttask.view;
source labels additionally require source.view. The operator workspace filter
is retained. The merged shell lets home use the available width: result/task cards share a
row from 1200px and stack below it; results fill the width when tasks are denied.
Metadata wraps with bounded title/summary previews. Guest-workspace chat entry
and direct web chat endpoints are denied, including for visiting operators.
No home-request KPI aggregation, new LLM call or migration.

The pipeline strip gates each component independently on the active workspace's
`collecteditem.view` (staged count), `aianalytics.view` (stored-analysis count),
and `job.view` (job activity only; operator queue controls live in SQLAdmin). A denied component makes no
query and renders neither its count nor activity/link; task/source access does
not imply these rights. With no permitted component or no selected workspace,
Home makes no pipeline data query. Session requests resolve membership/grants
afresh, so revocation applies on the next request, regardless of platform role.
[P10-T08](../audit/p10/p10-t08.md) supplies the permission gates. The stored-material
count is the literal CollectedItem row count in the active workspace, including
already analyzed materials, not a claim of analysis eligibility or backlog.
Job activity is an explicit preview of at most three newest pending/running
jobs (created_at descending, then id descending), not queue-wide totals. Both
running and pending counts describe only that preview; older running jobs can
be outside it. Pending does not imply immediate execution (run_at may be in the
future). Activity labels distinguish collect, analyze, digest, prune, learn and
reflect; unknown types use a neutral label, never an implied LLM call. Home adds
no total-count query or eligibility calculation for [P10-T09](../audit/p10/p10-t09.md).


Attention is implemented in the unified bell, not a second home block (see
[NOTIFICATIONS](../business/NOTIFICATIONS.md#current-web-bell-and-display-policy)). Mixed
analysis/digest feed and truly upcoming schedules remain deferred in [the phase tasks](../phases/p8-first-value-ui.md).
The current task preview is recent-by-creation, not a nearest-run claim. This
source change is not evidence of deployment or completed runtime validation.
The permission-gated chat entry and permitted social-task journey are accepted in
[P8-T39](../audit/p8/p8-t39.md); the overview description here records the current
route behavior.

### Get Dashboard Stats

```
GET /api/v1/dashboard/stats?platform_id=1&source_type=GROUP&since=2025-01-01
Authorization: Bearer <token>
```

**Query params:**
| Param | Type | Description |
|---|---|---|
| `platform_id` | int | Filter by platform |
| `source_type` | string | Filter by source type |
| `since` | date | Stats since this date |

**Permissions:** `source.view`

**Response:**
```json
{
  "total_sources": 10,
  "active_sources": 8,
  "total_platforms": 3,
  "active_platforms": 3,
  "total_analytics": 150,
  "total_topics": 25,
  "unread_notifications": 5,
  "sources_by_platform": {"VK": 7, "Telegram": 3},
  "sources_by_type": {"GROUP": 5, "CHANNEL": 3, "USER": 2},
  "analytics_by_period": {"DAY": 100, "WEEK": 50}
}
```

### Get Sources Summary

```
GET /api/v1/dashboard/sources?platform_id=1&source_type=GROUP&is_active=true&limit=50&offset=0
Authorization: Bearer <token>
```

**Permissions:** `source.view`

**Response:**
```json
[
  {
    "id": 1,
    "name": "My VK Group",
    "platform_name": "VK",
    "source_type": "GROUP",
    "is_active": true,
    "last_checked": "2025-10-15T10:00:00",
    "analytics_count": 30
  }
]
```

### Get Analytics Summary

```
GET /api/v1/dashboard/analytics?source_id=1&period_type=DAY&since=2025-01-01&limit=50&offset=0
Authorization: Bearer <token>
```

**Permissions:** `aianalytics.view`

### Get Source Trends

```
GET /api/v1/dashboard/trends/{source_id}?days=30&metric=sentiment
Authorization: Bearer <token>
```

**Query params:**
| Param | Type | Default | Description |
|---|---|---|---|
| `days` | int | 30 | Days to analyze (1–365) |
| `metric` | string | sentiment | `sentiment`, `activity`, `engagement` |

**Permissions:** `source.view`

**Response:**
```json
[
  {
    "date": "2025-10-01",
    "value": 0.75,
    "label": "positive"
  }
]
```

### Get Recent Notifications

```
GET /api/v1/dashboard/notifications/recent?limit=10
Authorization: Bearer <token>
```

**Permissions:** `notification.view`

### Get Topic Chains

```
GET /api/v1/dashboard/topic-chains?source_id=1&limit=50
Authorization: Bearer <token>
```

**Permissions:** `aianalytics.view`

### Get Topic Chain Details

```
GET /api/v1/dashboard/topic-chains/{chain_id}
Authorization: Bearer <token>
```

**Permissions:** `aianalytics.view`

### Get Topic Chain Evolution

```
GET /api/v1/dashboard/topic-chains/{chain_id}/evolution
Authorization: Bearer <token>
```

**Permissions:** `aianalytics.view`

---

## Analytics Aggregation

All aggregation endpoints use `ReportAggregator` and require authentication.

### Sentiment Trends

```
GET /api/v1/dashboard/analytics/aggregate/sentiment-trends?source_id=1&days=7&group_by=day
Authorization: Bearer <token>
```

**Permissions:** `aianalytics.view`

**Response:**
```json
{
  "trends": [
    {
      "date": "2025-10-15",
      "avg_sentiment_score": 0.75,
      "total_analyses": 5,
      "distribution": {
        "positive": 3,
        "neutral": 1,
        "negative": 1
      }
    }
  ],
  "period_days": 7,
  "group_by": "day"
}
```

### Top Topics

```
GET /api/v1/dashboard/analytics/aggregate/top-topics?source_id=1&days=7&limit=10
Authorization: Bearer <token>
```

**Permissions:** `aianalytics.view`

**Response:**
```json
{
  "topics": [
    {
      "topic": "AI Technologies",
      "count": 12,
      "avg_sentiment": 0.8,
      "examples": ["Example 1...", "Example 2..."]
    }
  ],
  "period_days": 7,
  "total_topics": 10
}
```

### LLM Stats

```
GET /api/v1/dashboard/analytics/aggregate/llm-stats?source_id=1&days=30
Authorization: Bearer <token>
```

**Permissions:** `aianalytics.view`

**Response:**
```json
{
  "providers": {
    "openai": {
      "requests": 150,
      "total_tokens": 45000,
      "request_tokens": 30000,
      "response_tokens": 15000,
      "estimated_cost_usd": 0.45,
      "avg_tokens_per_request": 300.0,
      "models": {
        "gpt-4o-mini": 120,
        "gpt-4o": 30
      }
    }
  },
  "summary": {
    "total_requests": 200,
    "total_cost_usd": 0.55,
    "period_days": 30
  }
}
```

### Content Mix

```
GET /api/v1/dashboard/analytics/aggregate/content-mix?source_id=1&days=7
Authorization: Bearer <token>
```

**Permissions:** `aianalytics.view`

### Engagement Metrics

```
GET /api/v1/dashboard/analytics/aggregate/engagement?source_id=1&days=7
Authorization: Bearer <token>
```

**Permissions:** `aianalytics.view`

### Grouped Analytics

```
GET /api/v1/dashboard/analytics/aggregate/grouped?group_by=themes&time_breakdown=false&entity_type=brand&source_id=1&days=7
Authorization: Bearer <token>
```

**Query params:**
| Param | Type | Required | Description |
|---|---|---|---|
| `group_by` | string | No | Default `themes`; `themes`, `sources`, `entities`, `intent`, `topic_chains`. `days` is web-only and returns 400 here. |
| `time_breakdown` | bool | No | Include per-date breakdown inside each group |
| `entity_type` | string | No | Filter entities by type (`person`, `brand`, `org`); only for `group_by=entities` |
| `sentiment` | string | No | Cross-axis filter: `positive`, `neutral`, `negative` |
| `media` | string | No | Cross-axis media_types containment filter: `text`, `image`, `video` |
| `source_id` | int | No | Filter by source |
| `scenario_id` | int | No | Filter by scenario |
| `days` | int | No | Look-back window |

**Permissions:** `aianalytics.view`

---

## Web chat attachments (P8-T44)

These are authenticated browser-session routes under `/app`, not `/api/v1`.
Mutation routes require CSRF and recheck the current chat actor and workspace.

| Method | Path | Behavior |
| --- | --- | --- |
| GET | `/app/chat/attachments/policy` | Return the current workspace/model attachment policy and the actor's staged-file state. |
| POST | `/app/chat/attachments` | Validate and privately stage one supported photo or document; returns a bounded policy/status response. |
| POST | `/app/chat/attachments/cleanup` | Remove specified staged files, or all staged files owned by the current actor. |
| POST | `/app/chat/attachments/{attachment_id}/delete` | Delete one staged file owned by the current actor. |

`POST /app/chat` accepts staged `attachment_ids` and an explicit `confirm_large`
signal. The server revalidates file ownership, workspace, current model capability
and limits before processing. Large/high-token inputs pause before any model spend
until the actor confirms; confirmation is bound to the actor/session and expires.
Extracted text is untrusted input. Attachments are staged privately and cleaned up
after the turn, cancellation or stop; no public file URL is exposed. Supported
formats and exact byte/page/token limits are recorded in the
[P8-T44 acceptance](../audit/p8/p8-t44.md).

## Web-chat evidence context (P12-T11)

`GET /app/chat` may receive `context_type`, `context_id` and `boundary`
(`cloud`, `company` or `local_only`) from a stored evidence handoff. These values
are selectors, not authorization: the server resolves the record under the
current workspace and ACL, and uses stored title, reference and boundary rather
than trusting client labels. The selected identity is pinned to the chat
session; a later POST re-resolves access and rejects a forged replacement.

Only `cloud` evidence is currently passed to `handle_web_message`. A
`company` or `local_only` selection may be displayed, but sending it returns
403 before the shared runtime because no end-to-end company/local model route is
implemented. A non-AJAX `GET /app/chat` without a context clears the selection.
See [P12-T11 acceptance](../audit/p12/p12-t11.md).

---

## LLM Providers

### Personal catalog (PR #229 integrated; 0109 folded into baseline_0118)

Both `/api/v1/llm/llm-providers` and `/api/v1/llm/llm-models` use the
active authenticated user's personal catalog, without workspace membership or
an operator/admin gate. `require_model_perm` remains the endpoint guard and
recognizes active-user self-service for these resources. IDs are owner-filtered;
foreign IDs are not editable. `owner_user_id` is not client-assignable. These
routes are integrated in dev. Owner-local ASGI evidence is recorded at its
original source SHA; it is not a test rerun on final dev and does not imply a
database migration or deployment.

Provider `uid` is required at creation, mutable and unique per owner; `name` is
a display label and numeric ID is immutable. HTTPS base URLs and bounded field
values are validated. `api_key` is write-only: an absent/empty key preserves
existing encrypted storage. Read responses never contain encrypted/plaintext keys;
`auth_header` is redacted to null because historical values may contain credentials.

The web UI uses CSRF-checked `POST /app/settings/models/save` for one atomic
provider+N models bundle (provider-only save supported), and
`POST /app/settings/models/default` for the same owner-locked default service.
Sparse edits preserve unspecified fields/models. Defaults are per-user and
capability, not global. Chat settings persist integer `agent_model_id`, with the
same owner/provider/activity/tier eligibility for options, save, probe and runtime;
image, video and audio resolution use the same gate, and the analyzer's failover
queue never offers another owner's model;
a chosen foreign/ineligible FK is rejected rather than resolved by name.

See [evidence and outstanding real acceptance](../audit/shared/personal-llm-ownership.md).

### Create Provider

```
POST /api/v1/llm/llm-providers/
Authorization: Bearer <token>
Content-Type: application/json

{
  "name": "OpenAI",
  "uid": "openai",
  "description": "OpenAI GPT models",
  "api_format": "openai",
  "base_url": "https://api.openai.com/v1",
  "auth_header": "Bearer",
  "is_active": true
}
```

Providers do not have an `is_default` field. Default selection belongs to
`LLMModel.is_default`; migration 0091 removed the obsolete provider flag.

**Permissions:** `llmprovider.create`

### List Providers

```
GET /api/v1/llm/llm-providers/?is_active=true
Authorization: Bearer <token>
```

**Permissions:** `llmprovider.view`

### Get Provider

```
GET /api/v1/llm/llm-providers/{provider_id}
Authorization: Bearer <token>
```

**Permissions:** `llmprovider.view`

### Update Provider

```
PATCH /api/v1/llm/llm-providers/{provider_id}
Authorization: Bearer <token>
Content-Type: application/json

{
  "is_active": false
}
```

**Permissions:** `llmprovider.update`

### Delete Provider

```
DELETE /api/v1/llm/llm-providers/{provider_id}
Authorization: Bearer <token>
```

**Permissions:** `llmprovider.delete`

---

## LLM Models

### Create Model

```
POST /api/v1/llm/llm-models/
Authorization: Bearer <token>
Content-Type: application/json

{
  "provider_id": 1,
  "name": "GPT-4 Turbo",
  "model_id": "gpt-4-turbo",
  "model_type": "text",
  "description": "OpenAI GPT-4 Turbo",
  "custom_endpoint_path": null,
  "input_cost_per_1k": 0.01,
  "output_cost_per_1k": 0.03,
  "max_tokens": 128000,
  "default_temperature": 0.3,
  "is_active": true,
  "is_default": false
}
```

**Permissions:** `llmmodel.create`

`model_type` accepts `text`, `image`, `embedding`, `decision`.
`custom_endpoint_path` is optional (migration 0086), used for `api_format=custom`.
List/detail responses include the endpoint path and usage/health counters.

### List Models

```
GET /api/v1/llm/llm-models/?is_active=true&provider_id=1&model_type=text
Authorization: Bearer <token>
```

**Permissions:** `llmmodel.view`

### Get Model

```
GET /api/v1/llm/llm-models/{model_id}
Authorization: Bearer <token>
```

**Permissions:** `llmmodel.view`

### Update Model

```
PATCH /api/v1/llm/llm-models/{model_id}
Authorization: Bearer <token>
Content-Type: application/json

{
  "is_default": true,
  "max_tokens": 8192
}
```

**Permissions:** `llmmodel.update`

### Delete Model

```
DELETE /api/v1/llm/llm-models/{model_id}
Authorization: Bearer <token>
```

**Response** `204 No Content` (default reassignment handled automatically)

**Permissions:** `llmmodel.delete`

---

## Sources

### List Sources

```
GET /api/v1/sources
Authorization: Bearer <token>
```

**Response** `200 OK`:
```json
[
  {
    "id": 1,
    "name": "My VK Group",
    "platform_id": 1,
    "source_type": "GROUP",
    "external_id": "group_123456",
    "params": {},
    "is_active": true,
    "last_checked": "2025-10-15T10:00:00",
    "last_item_id": 999,
    "created_at": "2025-01-01T00:00:00",
    "updated_at": "2025-01-01T00:00:00"
  }
]
```

**Permissions:** `source.view`

### Get Source

```
GET /api/v1/sources/{source_id}
Authorization: Bearer <token>
```

**Permissions:** `source.view`

### Create Source

```
POST /api/v1/sources
Authorization: Bearer <token>
Content-Type: application/json

{
  "platform_id": 1,
  "name": "My VK Group",
  "source_type": "GROUP",
  "external_id": "group_123456",
  "params": {}
}
```

**Response** `201 Created`.

**Permissions:** `source.create`

`Source.owner_user_id` is server-derived from the authenticated creator and is
not accepted or returned by this API schema. During collection, a present
`params.token_owner` is authoritative: it must be an active member of the source
workspace, and an invalid or stale value does not fall through to
`owner_user_id`. Without an override, the recorded owner is revalidated. With
no usable personal owner, collection uses only the deployment credential; there
is no workspace-owner token fallback. See the
[source ownership contract](TENANCY.md#tables) and
[P12-T16 audit](../audit/p12/p12-t16.md).

### Update Source

```
PATCH /api/v1/sources/{source_id}
Authorization: Bearer <token>
Content-Type: application/json

{
  "is_active": false
}
```

**Permissions:** `source.update`

### Delete Source

```
DELETE /api/v1/sources/{source_id}
Authorization: Bearer <token>
```

**Response** `204 No Content`.

**Permissions:** `source.delete`

**Refused** `409 Conflict` while an active task still reads the source:

```json
{
  "detail": {
    "error": "source_in_active_task",
    "task_ids": [2027]
  }
}
```

The last explicit source of a paused legacy task also blocks removal
(`source_is_last_task_source`). Otherwise resuming that task would select all
active sources. A current canonical plan, pinned trigger or unfinished run
returns `source_in_task_plan` with an empty `task_ids` list to protect private
task identities. Update the selection in the task first. Historical revisions
alone do not prevent source removal.

The same server check refuses a quarantined source (`source_quarantined`),
pending collection or analysis (`source_in_job`), or retained run/result,
action or digest dependencies (`source_retained_evidence`), without returning
private task IDs. A retained run can block even an older revision. Deleting
an eligible source also deletes its analytics and processing markers.

Web, [CLI](CLI.md) and [agent](../agent/AGENT.md) separately review and
confirm the current impact. The authenticated v1 DELETE request remains
the explicit action and does **not** accept or require a UI review token;
the same locked dependency and evidence holds apply.

## Tasks

P22 reserves a versioned API for canonical Task IDs. Existing v1 social and planner routes keep their own ID namespaces and response shapes. [P22 interface contract](../product/UNIVERSAL_TASKS.md#shared-interfaces)

### List Tasks

```
GET /api/v1/tasks
Authorization: Bearer <token>
```

**Response** `200 OK`:
```json
[
  {
    "id": 1,
    "name": "Daily Sentiment",
    "cron_expr": "0 9 * * *",
    "job_type": "analyze",
    "payload": {},
    "is_active": true,
    "next_run_at": "2025-10-16T09:00:00",
    "last_run_at": "2025-10-15T09:00:00",
    "last_status": "success",
    "last_error": null,
    "agent_scenario_id": 1,
    "created_at": "2025-01-01T00:00:00",
    "updated_at": "2025-01-01T00:00:00"
  }
]
```

**Permissions:** `agenttask.view`

### Get Task

```
GET /api/v1/tasks/{task_id}
Authorization: Bearer <token>
```

**Permissions:** `agenttask.view`

### Create Task

```
POST /api/v1/tasks
Authorization: Bearer <token>
Content-Type: application/json

{
  "name": "Daily Sentiment",
  "cron_expr": "0 9 * * *",
  "job_type": "analyze",
  "payload": {"period": "week"},
  "collection": {
    "content_types": ["posts", "comments"],
    "engagement_types": ["likes"],
    "limit": 250,
    "queries": ["доставка"],
    "city": {"name": "Киров", "mode": "prefer"},
    "comments": {"max_per_post": 5, "total": 40},
    "candidates": {"limit": 25, "confirm": "auto"}
  },
  "agent_scenario_id": 1,
  "is_active": true,
  "source_ids": [1, 2]
}
```

`collection` is task-owned collection intent. It is validated by the same parser
as the web editor and CLI, stored under `payload.collection` in canonical form,
and kept only for `collect`/`analyze`; `digest`, `prune`, `learn` and `reflect`
drop it. A task without the block keeps the posts-only default.

**Response** `201 Created`.

**Permissions:** `agenttask.create`

### Update Task

```
PATCH /api/v1/tasks/{task_id}
Authorization: Bearer <token>
Content-Type: application/json

{
  "is_active": false
}
```

The update is a partial patch. When supplied, `source_ids` replaces the full list of explicit links.
`collection` follows three explicit cases:
omitted keeps the stored block, `null` clears it, an object replaces it and is
validated (a malformed block returns `400`, the stored value is unchanged).
A `job_type` change to a non-collecting type also drops the block.

**Permissions:** `agenttask.update`

### Delete Task

```
DELETE /api/v1/tasks/{task_id}
Authorization: Bearer <token>
```

**Response** `204 No Content`.

**Permissions:** `agenttask.delete`

The task manager unlinks and disables sources owned by this task before
removal. Shared sources retain their current state. Source deletion is a
[separate action](#delete-source).

### Pause/Resume Task

```
PATCH /api/v1/tasks/{task_id}/pause?resume=true
Authorization: Bearer <token>
```

Set `resume=true` to resume, `resume=false` (default) to pause.

**Permissions:** `agenttask.update`

### Run Task (by ID)

```
POST /api/v1/tasks/{task_id}/run
Authorization: Bearer <token>
Content-Type: application/json

{
  "payload": {"extra_param": "value"}
}
```

**Response** `200 OK`:
```json
{
  "job_id": 42,
  "task_id": 1,
  "status": "success",
  "result": {...},
  "error": null
}
```

**Permissions:** `agenttask.update`

### Run One-off Task

```
POST /api/v1/tasks/run
Authorization: Bearer <token>
Content-Type: application/json

{
  "job_type": "collect_and_analyze",
  "payload": {},
  "source_ids": [1],
  "scenario_id": 1
}
```

Creates a temporary `@once` task and runs it immediately.

**Permissions:** `agenttask.update`

## Credentials

### List Credentials

```
GET /api/v1/credentials
Authorization: Bearer <token>
```

Returns the current user's personal credentials (secrets are encrypted, never returned).

**Permissions:** `credential.view`

### Disable Credential

```
PATCH /api/v1/credentials/{credential_id}/disable
Authorization: Bearer <token>
```

The deprecated compatibility alias
`PATCH /api/v1/credentials/credentials/{credential_id}/disable` remains supported.
Both routes invoke the same handler and require `credential.update`; the alias
is marked deprecated in OpenAPI. Clients should use the canonical single-segment
path. No alias removal is scheduled; removal requires a separately approved
breaking-change migration.

Deactivates the current user's credential (row kept for audit). A missing or
another user's credential returns `404`; no credential is updated in that case.

**Permissions:** `credential.update`

### Login Credential (interactive)

```
POST /api/v1/credentials/login
Authorization: Bearer <token>
Content-Type: application/json

{
  "platform": "telegram"
}
```

Initiates interactive login for a platform (e.g. telegram MTProto). Only `telegram` is supported.

**Response** `201 Created`: `CredentialResponse` object.

**Permissions:** `credential.configure`

### OAuth Credential

```
POST /api/v1/credentials/oauth
Authorization: Bearer <token>
Content-Type: application/json

{
  "platform": "vk"
}
```

Initiates OAuth flow for a platform (e.g. VK PKCE). Only `vk` is supported.

**Response** `200 OK`:
```json
{
  "authorize_url": "https://vk.com/...",
  "tenant_id": 1
}
```

**Permissions:** `credential.configure`

### Test Credentials

```
GET /api/v1/credentials/test
Authorization: Bearer <token>
```

Tests all platform credentials and reports status.

**Response** `200 OK`:
```json
[
  {"platform": "vk", "source": "api_hash", "status": "ok"},
  {"platform": "telegram", "source": "api_hash", "status": "ok"},
  {"platform": "telegram", "source": "mtproto", "status": "ok (bot @...)}
]
```

**Permissions:** `credential.view`

## Error Responses

| Code | Meaning |
|---|---|
| `400` | Bad request (invalid credentials, validation error) |
| `401` | Unauthorized (missing or invalid token) |
| `403` | Forbidden (insufficient permissions) |
| `404` | Resource not found |
| `422` | Validation error (Pydantic) |
| `500` | Internal server error |

All error responses follow this shape:
```json
{
  "detail": "Error message"
}
```

---

## Admin Panel

The sqladmin panel provides a web UI for managing all database entities.

**Base URL:** `http://localhost:8000/admin`

**Pages:** User, Role, Permission, Platform, Source, AgentScenario, BotAction,
AIAnalytics, Notification, LLMProvider, LLMModel, UserCredential.

### Password Administration

There is no anonymous password recovery route. Password changes and resets are
authenticated platform-operator actions; see
[ADMIN password routes](ADMIN.md#password-routes-outside-sqladmin).

### Change Password

```
GET /admin/user/change-password/{user_id}
POST /admin/user/change-password/{user_id} (form: current_password, new_password, confirm_password, csrf_token)
```

### Analytics Dashboard

```
GET /dashboard
GET /dashboard/topic-chains
```

---

## Schemas Reference

### User

```json
{
  "id": 1,
  "username": "string (3-50 chars)",
  "email": "valid email",
  "is_active": true,
  "is_superuser": false,
  "created_at": "ISO datetime",
  "updated_at": "ISO datetime"
}
```

### Token

```json
{
  "access_token": "JWT string",
  "refresh_token": "JWT string (login/register only)",
  "token_type": "bearer",
  "expires_at": 1735689600
}
```

### ScenarioResponse

```json
{
  "id": 1,
  "name": "string",
  "description": "string",
  "analysis_types": ["sentiment", "keywords"],
  "content_types": ["posts", "comments"],
  "scope": {},
  "base_prompt": "string",
  "media_overrides": {},
  "summary_prompt": "string",
  "is_active": true,
  "collection_interval_hours": 24,
  "created_at": "ISO datetime",
  "updated_at": "ISO datetime"
}
```

### LLMProviderResponse

```json
{
  "id": 1,
  "owner_user_id": 2,
  "uid": "openai",
  "name": "OpenAI",
  "description": "string",
  "api_format": "openai",
  "base_url": "https://api.openai.com/v1",
  "auth_header": null,
  "is_active": true,
  "created_at": "ISO datetime",
  "updated_at": "ISO datetime"
}
```

Removed grouping values `sentiment` and `content_type` return 400, listing:
themes, sources, entities, intent, topic_chains. Invalid sentiment/media filter
values return 422. Filtering precedes grouping, counts and date breakdowns.

### Split role catalogs and personal account operations

The target schema requires migration 0096 (prepared, not automatically applied).
Platform roles are `user`, `operator`, `admin`; workspace roles are independent
`owner`, `admin`, `manager`, `analyst`, `viewer`. Role DTOs expose `codename`,
`label`, text `description`, and a read-only `name` alias for one release.
Only platform admins may update operator grants, using exact registered
`domain.resource.action` keys. Role codenames are not freely editable.

`PUT /api/v1/users/{id}/platform-role` accepts `{"role": "operator"}` (or another
platform code) and reloads the platform admin before writing. Profile payloads
accept only username/email and never change authority. HTTP profiles never expose
password hashes. `POST /api/v1/auth/change-password` changes the caller's password
using the current password and does not require a workspace.

Workspace team AI access uses CSRF-protected
`POST /app/settings/members/{id}/ai`, with `enabled=1` or `0`. It is limited to the
current workspace and the same delegation restrictions as member-role changes.

### Operator financial exposure

`GET /app/billing/exposure` is a read-only platform-operator page (the same
`guard_superuser` rule as the queue page) pinned to the active workspace. It
renders three independent projections and shows an explicit unavailable state
instead of a fabricated zero when a read fails:

- today's payer-bound dispatches for the workspace from the personal billing
  ledger: settled, reserved, provider-reported and receipt-tariff reconstructed
  USD, open reservations and unknown-price attempts. `complete` is false while
  any of the last two is non-zero;
- provider/model pairs with `cost_certainty=undefined` dispatched attempts in the
  last 7 days, counted once per dispatch so a reconciliation does not inflate
  exposure;
- active catalog models whose ordinary tariff is 0/0 — an explicit free tariff
  and an unconfigured default are indistinguishable there, so this is a review
  list, not a claim of unknown pricing.

No payer identity, prompt, credential or provider payload is rendered. Legacy
attempts without payer attribution stay outside the ledger projection. The page
performs no writes and creates no billing account or reservation.

### Shared platform catalog (SQLAdmin only)

Platform records are global, with one row per `platform_type`. There is no
user/workspace platform configuration API. `GET /app/settings?tab=platforms`
uses the ordinary unknown-tab fallback; no platform data is loaded or rendered.
`POST /app/settings/platforms` is removed (404/405), including for administrators.

Authorized SQLAdmin platform management remains available under the existing
platform action grants. `params` JSON is the only runtime configuration source
for VK/Telegram API endpoints, VK API version and VK OAuth URLs; diagnostic API/CLI, collection
and Telegram delivery all use it. Missing/inactive/duplicate configuration fails
closed before provider I/O. Personal credentials and deployment-owned secrets
retain their separate secure stores; platform configuration never grants access
to another user's credentials or sources. Deletion remains disabled in SQLAdmin.
See [configuration and migration](CONFIGURATION.md#shared-platform-configuration)
and [tenancy boundaries](TENANCY.md#web-settings-and-ownedgranted-workspace-context).

### Action-audit support reads (P11-T12)

Authenticated workspace owners and admins may use the read-only endpoints:

- `GET /api/v1/audit/events` — requires `audit.action_audit` `VIEW`; returns at
  most 100 events.
- `GET /api/v1/audit/events/export` — requires `EXPORT`; returns at most 1,000
  events.

Both accept optional ISO timestamps `since` and `until` (default: the last 30
days; maximum range: 90 days), `before_id` for descending pagination, and
allowlisted `outcome` (`succeeded` or `unknown`) and `action` filters. Responses
contain only the safe audit envelope; denied/rolled-back diagnostics are not
exposed as durable rows. Every query is tenant-fenced. These endpoints do not
mutate business state, authorize cross-workspace support, or return
payment/delivery receipts. See the
[action-audit contract](../business/ACTION_AUDIT.md) for retention and security limits.

## Universal social task parity (P8-T29)

Current chat and task endpoints are part of the shared implementation described
in [P8-T29](../audit/p8/p8-t29.md); this documents code surfaces, not completion of the
product journey. The target is the chat as the primary workspace for
clarification, preview, execution, progress, results and follow-up, while the
dedicated management pages remain directly usable. The permitted collect/analyze interaction
contract is accepted in [P8-T39](../audit/p8/p8-t39.md). Keep recurring-task creation
and digest sending confirmation-gated.

API and web/CLI/admin/agent tools preserve identical source-scope, scenario and
data-window semantics. Preview is read-only; execution performs fresh
authorization and budget admission; existing task routes remain compatible.

### Composed research and confirmed report delivery (P8-T40)

The same task create/update and `/api/v1/tasks/plan` / `/run/plan` routes accept
version-2 definitions with bounded `pipeline.stages` and an independent
`digest.window`; see the [composed contract](../agent/AGENT_TASKS_PLAN.md#composed-research-and-digest-plans-p8-t40).
Use `job_type=analyze`. Scheduled definitions generate reports without sending.
`GET /api/v1/tasks/{task_id}/result?job_id={job_id}` returns permitted stage
receipts and a bounded report preview.

Treat the returned `task_url` as an opaque web link. A v1 schedule ID belongs
to the `agent` namespace. Its link `/web/tasks/legacy/agent/{id}` resolves
through the current workspace and the viewer's task visibility. An unavailable
mapping leads to the task list. Never build a canonical card URL by substituting
a schedule ID. Machine clients can resolve it with
`GET /api/v2/tasks/legacy/agent/{id}`. Existing numeric v1 operations still
address schedules.

`POST /api/v1/tasks/{task_id}/runs/{job_id}/digest/send?confirmed=true` explicitly
authorizes delivery of that retained generated report. Missing confirmation
returns 400, revoked membership/rights 403, and unavailable or unconfirmed
delivery 409. The service rechecks the caller and each frozen destination,
reuses per-part digest receipts, and never rebuilds the report. Sent parts are
skipped; uncertain parts require review. This does not enable automatic sends
or live VK search.


## Workspace VK history settings

`POST /settings/vk-history/enable` and `POST /settings/vk-history/disable` accept
exactly one `_csrf` and one `tenant_id` matching the active workspace. The
server resolves the actor and credential. Invalid forms return 400 or 403.
The web action redirects to Connections with a bounded status message.

Enabling requires active membership, source creation and message view access,
VK plan entitlements, a current personal login and successful provider probes.
Disabling remains available to the owner with active membership after loss of
configuration rights. It preserves the social credential. See
[VK metadata access and limits](../connectors/VK_METHODS.md#checking-message-history-access).

## Workspace mail connection settings (P12-T08)

These are CSRF-protected web form endpoints, not public generic credential CRUD:

| Route | Contract |
| --- | --- |
| `POST /app/settings/workspace-connections` | Create, or replace caller-owned connection by optional `connection_id`; `provider_id`, `method`, `label`, `account_login`, `app_password`. Only Mail.ru/Yandex app-password forms are enabled. Secret required on edits too. Unknown/duplicate keys and posted tenant/server overrides are rejected. Save is not verification. |
| `POST /app/settings/workspace-connections/{id}/check` | Explicit remote IMAP login check; form contains only `_csrf`. No reading or sending. |
| `POST /app/settings/workspace-connections/{id}/disable` | Disable and clear the local secret; form contains only `_csrf`. |

The current authenticated workspace, fresh active web membership, caller ownership
and workspace `source.create` preset grant are required for all mutations/checks.
No platform admin bypass. Foreign IDs return 403 without revealing their owner.
Successful actions redirect 303 to the existing connections tab. Validation
failures redirect with a generic value-free message. Existing personal
VK/Telegram credential and OAuth routes are unchanged; legacy settings creation
of generic business keys is rejected. Migration 0121 and limitations are in
[connector configuration](../connectors/CONNECTOR_CONFIGURATION.md).

## Business modules

New module routes use `/api/v1/<domain>/…` and the opt-in
`app.api.v1.conventions.business_router(domain, permission=...)`. Registered domains
and tags live in `BUSINESS_TAGS`: `crm`, `comms`, `planner`, `calendar`, `onec`,
`files`, `documents`, `commands`. These are conventions, not enabled features.
No existing routes are moved or silently opted in.

- Mount under the existing API entry router. `ApiScopeMiddleware` authenticates
  bearer JWTs, resolves active workspace membership and binds actor/permission
  context. `require_business_scope` rejects absent, mismatched or bypass scope;
  caller-supplied headers alone are never authority. Supply the existing
  `require_model_perm(...)` dependency for **each action group**, not a no-op
  or mere login check; services must recheck current rights at execution.
- Every route declares a typed `response_model` and registered tag. Run
  `validate_business_routes(router)` in each module's contract test. Responses
  are explicitly allowlisted projections, not ORM dumps or arbitrary dictionaries.
- Lists use `BusinessPage[Item]`: `items`, `limit` (1–100, default 50),
  `next_before_id` (positive ID or null). Read with a stable descending-ID cursor
  and a bounded SQL limit inside the current tenant; the envelope does not query,
  authorize or paginate for the caller.
- Router-handled errors contain exactly `code`, `message`, `request_id`.
  Documented statuses: 400, 401, 403, 404, 409, 422, 429, 500, 503. Validation
  input, exception details and provider messages are never copied. Request IDs
  reuse `RequestContextMiddleware`'s bounded opaque token, not an idempotency key.
  Pre-router API middleware retains its existing authentication/tenant error
  responses (`detail`); consumers must handle that transport boundary separately.
- A POST that creates a command sets `openapi_extra={"x-creates-command": True}`.
  Its `Idempotency-Key` header must be a single 1–128 character ASCII token
  (`A–Z`, `a–z`, digits, `_`, `.`, `:`, `-`). This dependency validates syntax
  **only**: the command service must atomically bind tenant + actor + operation +
  payload digest, reject payload mismatch and preserve unknown outcomes; it is
  not an execution/replay ledger and does not authorize a retry.
- Examples and schemas use synthetic IDs only. Never include personal data,
  paths, payloads, authorization material or credential examples.

### Canonical work tasks (v2)

`GET|POST /api/v2/tasks…` is the canonical local task namespace (P22-T07). It is
deliberately separate from `GET /api/v1/tasks`, which stays the social-monitoring
surface: the two meanings of "task" never share a route, so a wrong call fails
closed instead of launching the wrong job. Every route uses the business envelope
(`code`, `message`, `request_id`), sits behind `ApiScopeMiddleware` and rechecks
`planner.task.*` at execution.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/v2/tasks` | list with `limit`, `before_id`, `status`, `view=mine\|team`, repeatable `filters` (`today`, `scheduled`, `overdue`, `important`, `commitments`, `decisions`, `closed`) |
| GET | `/api/v2/tasks/run-window` | rolling authorized run results (`hours=1..168`, `limit`, `before_at`, `before_id`) |
| GET | `/api/v2/tasks/{id}` | read one task |
| POST | `/api/v2/tasks` | create; body is the canonical create schema with `visibility` |
| PATCH | `/api/v2/tasks/{id}` | edit with `expected_version`, `scope=occurrence\|series`, and full `UpdateTask` / `TaskReschedule` fields (`title`, `description`, `priority`, `status`, `visibility`, `category`, `tags`, `assignee_id`, `contact_id`, `parent_id`, `due_date`, `due_at`, `timezone`, `recurrence`) |
| GET | `/api/v2/tasks/{id}/plan` | read the published `ExecutionPlan` v1 (sanitized, without secrets or encrypted blobs; optional `?revision=`) |
| POST | `/api/v2/tasks/{id}/plan/preview` | inspect operations, bindings, payer requirements and runtime availability |
| POST | `/api/v2/tasks/{id}/plan/publish` | publish `plan` against `expected_version`; returns revision and task version |
| GET | `/api/v2/tasks/{id}/results` | read permission-filtered, JSON-safe conclusions, `post_evidence`, `collected_posts` and digests (`?run_id=`, `?limit=`, `?include_posts=`) |
| POST | `/api/v2/tasks/{id}/results/delete` | delete task-owned analysis results (`kind=analysis`) or tombstoned collected publications (`kind=collected\|all`) with optional `item_id` |
| GET | `/api/v2/tasks/runs/{run_id}/results` | current-permission-filtered artifacts and source coverage |
| POST | `/api/v2/tasks/{id}/pause` | pause an open task with `expected_version`, `comment`, and optional `pause_schedule` |
| POST | `/api/v2/tasks/{id}/complete` | complete work with `expected_version`; returns the successor |
| POST | `/api/v2/tasks/{id}/delete/preview` | deletion effects and a signed token |
| POST | `/api/v2/tasks/{id}/delete` | confirmed deletion with that token |
| POST | `/api/v2/tasks/{id}/runs` | run a published plan with optional `expected_revision` query parameter and required `Idempotency-Key` |
| POST | `/api/v2/tasks/{id}/runs/{run_id}/cancel` | cancel an active run of the task |
| GET | `/api/v2/tasks/{id}/runs` | run receipts, newest first |
| GET | `/api/v2/tasks/{id}/actions` | available actions and pending decisions |
| POST | `/api/v2/tasks/{id}/decisions/preview` | prepare a decision, returns its token |
| POST | `/api/v2/tasks/{id}/decisions` | close it with the token |
| GET | `/api/v2/tasks/legacy/{namespace}/{legacy_id}` | opaque legacy reference → canonical task |

Publication saves an immutable plan revision without starting a run. A paid plan requires
`pay_with_own_account=true`; the publisher's identity is stored as payer and checked at
admission. Each new all-connected saved-correspondence read pins its current account set.
Its coverage reports `stored_metadata` and `reader_required` until a live reader supplies
refresh evidence. [Implementation scope](../audit/p22/p22-t24.md)

Readable task results (`GET /api/v2/tasks/{id}/results`, powered by `task_results_data`)
enforce tenant, `planner.task.view`, source-level access, and `run_id` ownership before
returning bounded text conclusions, `post_evidence`, `collected_posts`, and digests.
Deletion semantics on `/api/v2/tasks/{id}/results/delete` mirror the web results UI:
`kind=analysis` deletes only `AIAnalytics` rows and leaves `CollectedItem` rows and existing
`AnalyzedContentReceipt` records intact (posts without receipts remain eligible for the next run),
whereas `kind=collected` and `kind=all` tombstone `CollectedItem` rows so those publications
are excluded from future collection and analysis runs for that task ([P22-T65 audit](../audit/p22/p22-t65.md)).

Pass the positive plan revision reviewed by the operator, for example
`POST /api/v2/tasks/42/runs?expected_revision=3`. A new request for an outdated
plan returns `409` without creating a job. Omitting the parameter selects the
current revision. Deploy all API workers before relying on this guard because
older versions ignore unknown query parameters.

Run-now binds the actor, the `Idempotency-Key` and the `(task, revision)`
fingerprint: a replay returns the first receipt with `replayed: true`, and a
different revision under the same key is `409`. Statuses: `403` rights refusal,
`404` absent or invisible (one answer, no existence oracle), `409` stale version
or replay conflict, `422` rejected plan or malformed page.


### OpenAPI exposure

`API_DOCS_ENABLED` controls `/docs`, `/redoc` and `/openapi.json` together.
When unset, they are enabled only for `ENVIRONMENT=development`, `test` or
`testing`; production and unknown environments default off, independently of
`DEBUG`. Explicit `true` opts in (operator access controls still required for a
production deployment); explicit `false` disables them everywhere. This does not
protect actual API endpoints or change bearer/membership checks. `app.openapi()`
remains available to the guarded offline reference generator without exposing an
HTTP endpoint.

### Module delivery checks

Each module card must name focused contract tests, source coverage gate,
`python scripts/reference/generate.py` followed by
`python scripts/reference/generate.py --check`, and, for schema work, an Alembic
upgrade → downgrade → re-upgrade on exclusive `test_schema` with full inventory
comparison and verified synthetic-record cleanup. Remote DB-exempt checks are
not substitutes for the local DB/integration gate.


## Web task and source surfaces

The canonical task UI is `/web/tasks`, `/web/tasks/{id}`, `/web/tasks/new`
and `/web/tasks/calendar`. Run receipts use `/web/tasks/{id}/run-history`
and `/web/tasks/{id}/runs/{run_id}/status`; the shared progress macro renders
both the live modal and history. Viewing the task hub requires planner-task
VIEW permission; an agent-only viewer receives a terminal 403.

For a rejected web launch or the principal's own polled run, the optional
`auth_provider`, `auth_label` and `auth_url` identify a recovery action.
`reauth_required` and `reauthorization_required` both use the rejected
binding. A partial read or failed step can also identify the provider from
typed authentication errors in its source coverage. The web server chooses
a fixed local route. It never uses an account login, external URL, free-form
error, first binding or a later plan revision for this choice.

| Evidence | Recovery action |
| --- | --- |
| Personal VK selection | Start VK ID login |
| Telegram session | Open Telegram account management |
| Gmail, Yandex Mail, Mail.ru Mail or custom IMAP | Open the email card and let the user choose the account |
| Yandex Disk, Mail.ru Cloud or Bitrix24 | Open the corresponding connection card |
| Several failing providers, an old untyped refusal or lost task authorization | Open Connections without selecting a provider |

Other viewers of a shared run receive no personal reconnect action. These
fields are web-only. Public task receipts and notification text remain bounded
and contain no account identifier or reconnect URL.

The trailing-slash task list redirects to the hub. Historical agent-task
`/web/tasks/{id}/edit` and `/web/tasks/?task_id={id}` links resolve the legacy
namespace mapping before redirecting to the canonical editor; an unavailable
mapping redirects to the hub. Retired task progress, old job-modal JSON,
assignment-result forms are absent (404/405). The compatibility create form
still posts to `/web/tasks`. Unsupported operations remain subject to normal
authorization and request validation.
The bare web aliases remain supported through the intentional dual mount.
API v1/v2 task and source contracts are unchanged.

Source settings remain on `/web/sources`, source detail and their dialog
variants. The unused source analysis-progress fragment, standalone analyze
and toggle actions are retired; edit source settings or run a linked task.
Single-source collect actions are also retired: collection runs through a task,
not the source edit form. A collection-only task collects publications from its
selected sources without an analysis scenario. Adding an analysis scenario
requests the separate analysis stage. There is no direct source launch endpoint.
