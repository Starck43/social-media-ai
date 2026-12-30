# Configuration Reference

Application-level configuration comes from environment variables. Load it from
a `.env` file or pass it directly to the process. Personal credentials and
workspace recipients belong in the database as described below.
**Never commit `.env` files.**

The application reads config from `app/core/config.py` (Pydantic `Settings`).

## Application credentials and recipient boundaries

| Scope | Storage | Purpose |
|---|---|---|
| VK application | env: `VK_APP_ID`, `VK_SERVICE_KEY`, `PUBLIC_BASE_URL`; connector catalog | App identity, L1 service access, OAuth endpoints and registered callback. Legacy inputs are described below. |
| Shared Telegram bot | env: `TELEGRAM_BOT_TOKEN` | Bot API transport; one bot may serve multiple workspaces. |
| Legacy personal integrations | encrypted `user_credentials` | VK access/refresh tokens after migration 0124 and legacy Telegram vault sessions; user-scoped, not workspace-consented. Telegram rollout requires the grant-based path below. |
| Personal-account reuse foundation (draft) | encrypted `personal_connector_authorizations` + `workspace_authorization_grants` | Single personal authorization, explicit independent consent in each workspace; Telegram-only bounded phone/code/2FA API/web journey, explicit source picker and default-OFF queued runtime. Recovery requires same subject and per-workspace reconsent. Temporary attempts live in `telegram_login_attempts`; minimal replay keys survive metadata retention. Code-first, not yet final-tested or rollout-approved. |
| Workspace digest recipients | `tenant_channels`, active and `is_digest_target=True` | Owned destination IDs for this workspace only; use existing binding workflow, then Settings → Channels to toggle digests. |
| Operator notifications | optional env: `TELEGRAM_ADMIN_CHAT_ID` | Fixed-template operator-alert destination; never a workspace notification fallback. |
| Agent access bootstrap | `TELEGRAM_OWNER_IDS` | Telegram **user IDs**, not chat/channel IDs; distinct from the notification destination and workspace memberships. |

Keep infrastructure settings (`POSTGRES_URL`, `SECRET_KEY`, `CREDENTIALS_KEY`)
in env/your deployment secret store. Preserve and back up `CREDENTIALS_KEY`
securely: replacing it without re-encryption makes existing vault/provider keys
unreadable. No actual secret values belong in documentation or source control.

`TELEGRAM_DIGEST_CHANNEL_ID` and `MAX_CHANNEL_ID` remain accepted by Settings
for compatibility, but digest delivery ignores both. Do not add them to new
installations. `TELEGRAM_ADMIN_CHAT_ID` is never consulted for digest delivery.
An installation with only env destinations must explicitly register/enable its
workspace recipient; no automatic binding or schema migration is performed.
Broadcast result keys are now uniformly `transport:chat_id`, including bootstrap.

**Notification isolation:** workspace notifications require an explicit active
owned recipient. Only `send_operator_alert(event_code)` consults the admin chat,
and its text comes from a fixed catalog. The legacy `send_critical_alert` shim
discards all free-form title/message/error details. Collection errors retain a
generic source-owned DB notification and emit only a generic operator event.
Missing admin configuration does not redirect messages to a client workspace.
See [notification boundaries and remaining limits](../business/NOTIFICATIONS.md).

See [connector configuration](../connectors/CONNECTOR_CONFIGURATION.md) for provider-specific mail forms, encrypted workspace connections, IMAP checks and migration 0121.

### Provider presentation catalog

`app/integrations/catalog/` is the code-owned, versioned source for provider
labels, descriptions, categories, local icon paths, form fields, setup guidance,
availability and the narrowly implemented capabilities. Presentation changes do not
change the saved mail contract (`CATALOG_VERSION`); version that contract only
with an explicit compatibility plan. `Platform` is a separate
platform-level runtime configuration; email has two provider definitions.
`app/static/icons/providers/` contains neutral local glyphs, not official logos.
Reusable Jinja macros in `app/web/templates/web/components/provider.html` render
icons, headings and fields; templates must never inline untrusted SVG or secrets.

See [personal account reuse](../connectors/CONNECTOR_ACCOUNT_REUSE.md) for the owner-approved
per-workspace consent model and its explicit delivery gates. Telegram must not
use a deployment-wide personal session. The legacy HTTP terminal login is now
refused with a fixed 409 until supported web authorization is implemented.
VK retains its existing personal-credential flow. Yandex Mail and
Mail.ru Mail support workspace configuration and an explicit IMAP login check
only: no mailbox synchronization or sending. Yandex Disk, Mail.ru Cloud,
Bitrix24, 1C and local gateway are catalog descriptors only: their schemas and
icons do not enable forms, network access, transport, synchronization or writes.
`availability` is presentation metadata, not authorization or proof of health.
The workspace manager's allowlist, role/tenant checks and encrypted secret
storage remain authoritative. Catalog fields and platform records are not a
place for user secrets; deployment credentials remain in the secret store.


## Workspace subscription provider (P2-T16 foundation)

`SUBSCRIPTION_PAYMENT_PROVIDER=yookassa` selects YooKassa API v3 by default.
`SUBSCRIPTION_PAYMENT_MODE=test` is the only accepted mode in this increment;
`live` and unknown providers are rejected by configuration validation.
`SUBSCRIPTION_CHECKOUT_ENABLED=false` is the safe default. This increment adds
configuration only: no checkout/webhook routes, purchase persistence or entitlement
activation are implemented by these settings. Setting the flag does not supply
those missing paths or authorize provider calls.

| Setting | Default | Meaning |
| --- | --- | --- |
| `SUBSCRIPTION_PAYMENT_PROVIDER` | `yookassa` | Selected provider, not a payment authorization |
| `SUBSCRIPTION_PAYMENT_MODE` | `test` | Test-only contract; not merchant verification |
| `SUBSCRIPTION_CHECKOUT_ENABLED` | `false` | Reserved opt-in gate; does not enable live payments |
| `YOOKASSA_SHOP_ID` | empty | Test merchant's ASCII numeric shop ID |
| `YOOKASSA_SECRET_KEY` | empty | Test merchant key, redacted/excluded from settings serialization |
| `YOOKASSA_RETURN_URL` | empty | Server-configured HTTPS browser return, never payment proof |
| `YOOKASSA_HTTP_TIMEOUT` | `15` | Future adapter timeout, 1–30 seconds |

Do not put credentials in Notion, Git or PR comments. Use the deployment secret
store/private `.env`. Empty credentials preserve existing deployments without
activating payment behavior. A return URL, when supplied, must be HTTPS on port
443/8443 (or implicit 443), without embedded credentials, fragment or whitespace.
It is not the notification URL. Configure Basic Auth notifications in the
YooKassa Merchant Profile only after a webhook endpoint is actually implemented
and its HTTPS URL has been approved; no webhook signature secret is invented.

YooKassa test stores use the same API host as live stores. A `test` configuration
label is not proof that credentials belong to a test store. The future adapter
must verify retrieved payment `test=true`, merchant, amount/currency and purchase
binding before accepting evidence; fake callbacks and browser redirects never
grant access. The official contract and remaining work live in
[SUBSCRIPTIONS](SUBSCRIPTIONS.md).

**Migration dependency:** P2-T15 first introduced `tenants.plan_expires_at` and
`entitlement_usage` in revision `0117`; Q-14 later incorporated that schema into
frozen `baseline_0118`. The checked-in chain continues with `0119` for workspace
offboarding, `0120` for shared platform configuration, `0121` for workspace
connections, `0122` for knowledge/document evidence, and `0123` for source
member ownership; `0118` is not a free revision number. Do not recreate the entitlement fields or replay the removed numbered migrations. Fresh-schema
and legacy-schema transition rules are in [DEPLOYMENT](DEPLOYMENT.md). Before
any separately approved subscription-schema work, inspect the actual integrated
graph and reserve a distinct revision on its current head; never infer it from an
old planning snapshot. The #246 → #252 → #253 integration sequence is historical
and complete.

## Optional same-host runtime observation

`RUNTIME_STATE_DIR` is unset by default. An API alone does not prove that
`python -m app.runtime` is running. Set an absolute path to one trusted local
POSIX directory **in both API and runtime environments** to enable `/runtimez`.
Example configuration only: `RUNTIME_STATE_DIR=/var/lib/social-media-ai/runtime`.
The operator must provision ownership/access for the service user; the runtime
creates the directory with mode 0700 and its files with mode 0600. Do not point
this at a customer-controlled directory, symlink, FIFO or a network filesystem.

The same OS user, host/kernel lock namespace and directory must be shared.
Containers need an explicitly reviewed local shared mount and matching UID;
this change does not edit Compose or deploy a volume. Independent paths/hosts
are independent observations, not global runtime uniqueness. Do not enable a
new profile during an incident as a supposedly read-only probe.

With the option enabled, runtime takes a nonblocking exclusive local owner lock
before default-task bootstrap. A duplicate owner or inaccessible directory
aborts before bootstrap. Keep `owner.lock` in place; never unlink/replace it to
force a start. The lock is not a DB/distributed lease, job claim or authorization
mechanism. Unset configuration preserves the existing startup path and reports
`unconfigured`, never green, from `/runtimez`.

A random runtime ID changes per start. Runtime publishes `starting`, then
`running` after bootstrap, every 15 seconds on its event loop, and `stopped` at
shutdown; ownership stays held until component cleanup finishes. Heartbeat or
component failure cancels/drains the supervised tasks before releasing ownership.
No scheduler/worker/listener progress is inferred; a responsive event loop can
coexist with failing jobs, broken credentials or disconnected channels.

## .env.example

```bash
# ─── Application ───────────────────────────────────────────────
ENVIRONMENT=development        # development | production
DEBUG=false
HOST=0.0.0.0
PORT=8000
SECRET_KEY=change-me-in-production   # Pydantic: required, generate with:
                                     # python -c "from secrets import token_urlsafe; print(token_urlsafe(64))"
BACKEND_CORS_ORIGINS=["http://localhost:3000","http://localhost:8000"]

# ─── Database ──────────────────────────────────────────────────
POSTGRES_URL=postgresql://user:pass@localhost:5432/social_media
DB_SCHEMA=public

# ─── Redis (active admin rate-limit storage; Celery remains optional) ─
REDIS_URL=redis://localhost:6379/0

# ─── JWT / Auth ───────────────────────────────────────────────
ALGORITHM=HS256
ACCESS_TOKEN_EXPIRE_MINUTES=43200    # 30 days in dev, capped at 60 in prod
REFRESH_TOKEN_EXPIRE_DAYS=30
LOGIN_TIMEOUT_MINUTES=15             # counting window and lockout duration, shared by all login surfaces
MAX_LOGIN_ATTEMPTS=5                 # failed attempts per account before the lockout
LOGIN_IP_MAX_ATTEMPTS=20             # failed attempts per client address, across accounts
MAX_WORKSPACE_MEMBERS=2              # people one workspace may hold (owner + invited), all tiers

# ─── Password Policy ──────────────────────────────────────────
PASSWORD_MIN_LENGTH=8
PASSWORD_REQUIRE_UPPERCASE=true
PASSWORD_REQUIRE_LOWERCASE=true
PASSWORD_REQUIRE_NUMBERS=true
PASSWORD_REQUIRE_SPECIAL=false

# ─── Rate Limiting ────────────────────────────────────────────
CHANGE_PASSWORD_RATE_LIMIT=5/minute

# ─── Admin Panel ──────────────────────────────────────────────
ADMIN_ENABLED=true

# ─── External Platforms (optional — app boots without them) ───
# VK
VK_APP_ID=
VK_SERVICE_KEY=             # VK "Сервисный ключ доступа" (L1)
VK_CLIENT_ACCESS_KEY=       # compatibility credential; current VK ID exchange does not send it
# VK_REDIRECT_URI=  # Optional override for <PUBLIC_BASE_URL>/api/v1/social/callback

# Telegram (Bot API)
TELEGRAM_BOT_TOKEN=
TELEGRAM_API_ID=          # L2 MTProto
TELEGRAM_API_HASH=        # L2 MTProto
# Never place a user session in the environment.
TELEGRAM_ADMIN_CHAT_ID=   # fixed-template operator alerts only

# Telegram (Channels)
TELEGRAM_OWNER_IDS=       # Telegram user IDs eligible for owner bootstrap
# Digest recipients: workspace channel bindings in DB, not env

# MAX
MAX_BOT_TOKEN=
MAX_API_URL=https://platform-api2.max.ru
MAX_OWNER_ID=             # MAX user id for agent chat
# MAX digest recipients also come from workspace channel bindings

# ─── Tenancy ──────────────────────────────────────────────────
CREDENTIALS_KEY=          # Fernet key — generate with:
                          # python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
DEFAULT_TENANT_SLUG=owner

# ─── Personal data (P13-T02) ──────────────────────────────────
# Separate from CREDENTIALS_KEY by decision D8. First encryption key is active.
PII_ENCRYPTION_KEYS=      # comma-separated Fernet keys; see docs/platform/PII_PROTECTION.md
PII_INDEX_KEY=            # urlsafe-base64 >= 32 bytes; kept stable, never rotated with the above

# ─── Scheduler ────────────────────────────────────────────────
SCHEDULER_ENABLED=true
SCHEDULER_POLL_SECONDS=30
SCHEDULER_TIMEZONE=Europe/Moscow

# ─── Agent ────────────────────────────────────────────────────
AGENT_MODEL=              # explicit LLMModel name inside the acting personal catalog; empty = auto-resolve
AGENT_HISTORY_LIMIT=20    # soft replay boundary aligned to user turns
AGENT_CONTEXT_LIMIT=131072 # estimated input and output reserve
AGENT_MAX_ITERATIONS=6    # max tool-call rounds per user message
AGENT_DAILY_COST_LIMIT=5.0  # USD cap (agent + digests combined) per UTC day
AGENT_MAX_TOKENS=1024     # reply size cap for chat
AGENT_TEMPERATURE=0.4

# ─── Background Jobs ──────────────────────────────────────────
JOB_MAX_ATTEMPTS=3
JOB_RETRY_BACKOFF_SECONDS=300

# ─── Data retention ───────────────────────────────────────────
DATA_RETENTION_MONTHS=1        # calendar months; minimum 1; deletion is irreversible

# ─── Collection freshness ─────────────────────────────────────
SOURCE_STALE_HOURS=24          # hours; an active source unchecked longer is reported stale

# ─── LLM ──────────────────────────────────────────────────────
LLM_REQUEST_DELAY=3000         # ms between requests (rate limit)
LLM_DEFAULT_TIMEOUT=90.0       # seconds
LLM_DISPATCH_SEAM_ENABLED=false # strict dispatch seam; needs the P21-T13…P21-T16 foundations

# ─── Logging ──────────────────────────────────────────────────
LOG_LEVEL=INFO
```

---

## Variable Reference

### Application

| Variable | Default | Description |
|---|---|---|
| `ENVIRONMENT` | `development` | `development` or `production` (affects token expiry, password policy) |
| `DEBUG` | `false` | Enable debug mode |
| `HOST` | `0.0.0.0` | Bind address |
| `PORT` | `8000` | Bind port |
| `SECRET_KEY` | *(required)* | Pydantic JWT signing key |
| `PUBLIC_BASE_URL` | *(empty)* | Absolute public HTTP(S) base URL used in unsubscribe links and VK OAuth callbacks. Greeting/campaign scheduling fails closed with `503` until configured; set the externally reachable host for each environment. |
| `TOKEN_URL` | `/api/v1/auth/login` | OAuth2 login URL advertised in OpenAPI. Changing it does not remount API routes. |
| `BACKEND_CORS_ORIGINS` | `["http://localhost:3000", "http://localhost:8000"]` | Active CORS allowlist; set as a JSON list in the environment |

### Database

| Variable | Default | Description |
|---|---|---|
| `POSTGRES_URL` | *(required)* | Async PostgreSQL connection string (`postgresql+asyncpg://user:pass@host:port/db`) |
| `DB_SCHEMA` | `public` | PostgreSQL schema name |
| `DB_POOL` | `pool` | Async engine connection reuse: `pool` reuses connections, `null` opens one per session. A pooled asyncpg connection belongs to the event loop that opened it, so a process that runs parts of its work in another loop (the test suite runs several unittest-style cases in a loop of their own) must use `null`. |

### Redis

The active admin SlowAPI limiter constructs Redis storage during ASGI import,
so the Redis Python client is part of the core package. Celery remains a frozen,
optional compatibility profile.

| Variable | Default | Description |
|---|---|---|
| `REDIS_URL` | `redis://localhost:6379/0` | Active admin SlowAPI rate-limit storage and frozen Celery compatibility. The Redis Python dependency remains core; this does not authorize starting Redis/Celery. |

### Calendar connections

Google Calendar OAuth uses the deployment's `GOOGLE_CALENDAR_CLIENT_ID` and
`GOOGLE_CALENDAR_CLIENT_SECRET`; its registered callback must match
`PUBLIC_BASE_URL` plus `/settings/oauth/google_calendar/callback`.
Use HTTPS in deployment. Local development supports
`http://localhost/settings/oauth/google_calendar/callback` with
`PUBLIC_BASE_URL=http://localhost`. Use distinct web clients for Calendar and Gmail.
For Google sign-in, configure `GOOGLE_AUTH_CLIENT_ID` and
`GOOGLE_AUTH_CLIENT_SECRET` and register `/web/auth/oauth/google/callback` on
the same origin. Sign-in and existing-account linking use an explicit provider-subject association.
A matching email is not proof of an existing account. Link from account settings
within ten minutes of authenticating to that account; do not backfill links from email.
Accounts created by the former email-only OAuth flow without a password or a stable
binding require separately verified operator recovery; do not enable the old flow.
Choose the
read-only OAuth scope (`calendar.events.readonly`) when event writes are not
needed. The writable scope is `calendar.events`; per-connection write consent
is still required. Connecting explicitly authorizes calendar reads and starts
the connection's scheduled sync. Yandex uses an application password supplied
for that connection and the fixed `https://caldav.yandex.ru` endpoint; it has
no deployment-level endpoint override. `POST /api/v1/calendar/discover/yandex`
uses those credentials to list available calendars without saving the credentials
or creating a connection; connect only after selecting a returned calendar.
When the selected calendar has no locally indexed events, event listing checks
provider availability: it returns an empty list only when the provider confirms
the calendar is empty, reports `sync_required` when events need initial indexing,
and reports the source unavailable when it cannot verify the provider.

Yandex Disk browser authorization is available in Settings → My connections when
the deployment supplies `YANDEX_DISK_CLIENT_ID` and `YANDEX_DISK_CLIENT_SECRET`
for a dedicated Yandex OAuth application registered for `cloud_api:disk.read` only.
Optional write consent requires a **second** application with exactly
`cloud_api:disk.read` and `cloud_api:disk.write`. Configure its separate
`YANDEX_DISK_WRITE_CLIENT_ID` and `YANDEX_DISK_WRITE_CLIENT_SECRET` pair.
[Yandex does not support simultaneous different permissions on a single app](https://yandex.com/dev/id/doc/en/concepts/glossary#r).
Do not reuse a sign-in, Mail, Calendar or read-only Disk client. If the write
pair is missing, incomplete or reused, names and reads remain available and
new write consent is blocked. Register the same exact callback for both apps.
Use `<PUBLIC_BASE_URL>/settings/yandex-connections/oauth/callback`.
Use an HTTPS origin, or a registered loopback HTTP origin for local development.
The initial request is always read-only. A single quick selection allows reads.
Alternatively, select up to ten non-overlapping folders per authorization and
choose names only (default), read, or read and write consent for each. The app verifies every
folder before saving the batch in one transaction. Although Yandex can grant
access to the entire Disk, each connection is limited to its selected root.
Changing read access preserves exclusions on nested folders. Switching between
names and reads is local. Adding or removing write consent requires a separate
confirmation and new OAuth grant in the original account. A mixed selection
uses the original read grant for names and reads and a separate grant for the
selected read/write folders. The provider grant covers the whole Disk. The app
checks each token against its issuing client ID, compares the stable
[Yandex user ID](https://yandex.ru/dev/id/doc/ru/user-information) across
clients (the app-specific `psuid` differs) and verifies the folders before saving. Cancellation,
a different account or a stale mount leaves the saved selection unchanged.

Consent does not enable file operations. The runtime still denies creation,
modification and deletion. There is no verified document editor integration
or additional editor scope requested here. Keep the separate P23-T15 gate.
Complete the OAuth callback within ten minutes. Folder choice
then has up to one hour, bounded by token lifetime. Both steps must use the same
process and browser session. Restarting the process interrupts unfinished setup.

The browser separates read and read/write device grants per workspace
and owner on this deployment. The opaque identifier is stable across retries
as long as the callback origin and server signing key stay the same. Yandex
limits device tokens to 30 per user and client and can retire the oldest.
If an initial read-only request also offers write access, cancel it and check
the Disk client configuration.

### Google and Yandex ID sign-in buttons

Use the dedicated sign-in clients. Host the SDK frame on a separate hostname.
For the default local app at `http://localhost`, the frame loads from `http://127.0.0.1`.
Register the frame host `127.0.0.1` for the Yandex ID button and add `http://127.0.0.1`
to Google's **Authorized JavaScript origins**. Keep any existing app origins.
The proxy must preserve Host. An HTTP deployment can use the SDK's standard
Yandex button if the personalized frame requires HTTPS.

For production, set `SOCIAL_WIDGET_ORIGIN` to a dedicated HTTPS origin outside
the app's cookie scope. Only serve `/web/auth/widget-frame` and
`/static/js/social-provider.js` there. Register that hostname with Yandex ID
and that origin with Google. Never grant this host credentialed CORS access.
Without a separate origin the ordinary OAuth forms work on their own. Keep the
two registered redirect URIs under `PUBLIC_BASE_URL` at
`/web/auth/oauth/google/callback` and `/web/auth/oauth/yandex/callback`.

The [Google Identity Services button](https://developers.google.com/identity/gsi/web/guides/display-button)
returns a signed ID token with a one-time nonce. The [Yandex ID button](https://yandex.ru/dev/id/doc/ru/suggest/script-sdk-suggest)
requests a code with PKCE and uses the server callback. No implicit token receiver or
Google One Tap prompt is required. Each SDK loads in a separate document. If a browser
or provider blocks embedding, the original redirect forms remain available.
Check both buttons and redirects with a dedicated test account after configuring
each origin. A simulated provider does not prove that a particular host supports the SDK.

Sign-in requires a dedicated registered Yandex ID client (`YANDEX_AUTH_CLIENT_ID`,
`YANDEX_AUTH_CLIENT_SECRET`) with `/web/auth/oauth/yandex/callback` and `login:email`, `login:info`, `login:avatar`.
Registration, sign-in and explicit linking request all three. For both Google
and Yandex ID, the app fills missing account names and portraits only after
confirming the provider subject. Existing local values and portrait reset
decisions are preserved. If recent authentication expired, linking requires
the current account password or an existing bound sign-in provider. Portraits
are fetched from the [fixed Yandex endpoint](https://yandex.ru/dev/id/doc/ru/user-information)
or Google profile paths on `lh3.googleusercontent.com`, without credentials
or redirects. No provider photo URL is served to the browser.
The Disk client is never a sign-in fallback. Check other connectors before switching clients. Existing grants bound to a different client
need fresh consent. Changing a client's permissions can revoke its existing
tokens. See [Yandex OAuth](https://yandex.ru/dev/id/doc/ru/codes/code-url)
and [revocation](https://yandex.ru/dev/id/doc/ru/tokens/token-invalidate).

New grants store access, expiry and any refresh token encrypted together.
The next authorized read renews a refreshable grant after 75% of its lifetime
or 90 days, whichever comes first. There is no background keepalive. Yandex
can expire both tokens during inactivity. An interrupted or rejected rotation
may require a new sign-in. Older token-only connections require a fresh OAuth
grant to gain automatic renewal. Choose the same folder, update task bindings
to the new connection, then disconnect the old one. Disconnecting deletes local
credentials. Folders selected together with the same grant share a single token rotation. Removing
one leaves the others connected. If the initiating folder is removed during
renewal the other folders may need fresh consent. Disconnecting Disk in Settings
removes all of the owner's Disk credentials for the current workspace. The
account holder can revoke the grant in Yandex ID.

Mail.ru Cloud uses the fixed HTTPS authority `webdav.cloud.mail.ru`. Users
enter their account and an external app password, verify access, then confirm a
folder. Choose `Полный доступ к Облаку (WebDAV)` in Mail.ru's app-password
settings. If a newly issued WebDAV password is still refused, full access to
mail, cloud and calendar is an optional fallback that grants additional rights.
The connector sends only bounded WebDAV metadata requests. If a folder response
exceeds 256 KiB, select another folder or split its contents into subfolders in
Mail.ru Cloud. The app
password is held in process memory during selection (ten minutes maximum), then
stored encrypted only after confirmation. Disconnecting deletes the local
credential; the account holder can revoke it in Mail.ru. Both pickers require
a single application process or routing that keeps the whole setup on one
process.

### Registering the Yandex application

The flow refuses to start unless all three values are present, so the Settings
button appears only after the application exists:

1. Open <https://oauth.yandex.ru/client/new/> (not the `/client/new/id/` link: that
   creates the API-only type and offers no user permissions). Choose the type
   **Для авторизации пользователей**; the type cannot be changed later.
2. Name: the product name a user recognises on the consent screen, plus icon and a
   reachable contact email.
3. Platform **Веб-сервисы**, Redirect URI exactly
   `<PUBLIC_BASE_URL>/settings/yandex-connections/oauth/callback`. Scheme,
   host, port and path must match; query and fragment are ignored. Add a separate
   local-development URI if needed — the console may reject plain loopback HTTP, and
   in that case test locally with a manually issued token instead.
4. Under «Доступ к данным» select **«Чтение всего Диска»** (`cloud_api:disk.read`).
   For optional write consent, register a separate app for read and write using
   the same callback and the write pair above. Each callback and refresh uses
   its own client and checks the exact requested set, excluding `disk.info`,
   `app_folder` and unrelated scopes. Yandex can omit the scope on a full grant.
5. Create the application and copy **ClientID** and **ClientSecret** into
   `YANDEX_DISK_CLIENT_ID` / `YANDEX_DISK_CLIENT_SECRET`, with `PUBLIC_BASE_URL` set
   to the bare origin (scheme + host + optional port, no path — a path silently
   disables the OAuth form). Restart the runtime.
6. Unverified services show users a warning on the consent screen and have
   verification requirements; check the application's status in the console before
   promising the one-button experience to real users.

See the Disk renewal and reconnection procedure above for token expiry.

Planner-to-calendar writes use the existing `calendar.event_write.v1` business
capability, which is disabled by default. Set
`CALENDAR_EVENT_WRITE_ENABLED=true` to enable it after review. Set
`KILL_CALENDAR_EVENT_WRITE=true` to block writes; the command ledger rechecks
this kill switch at execution, and it takes precedence over enablement. These
flags control writes only; they do not disable reads or scheduled sync. A
connected calendar is read after explicit connection consent; disconnect that
connection to stop its sync. No live Google or Yandex provider call is part of
local configuration validation.

For calendar-owned planner tasks, deadline-relative reminder presets are
unavailable because the provider controls the schedule. Custom-time reminders
remain supported; dispatch reads the current provider schedule and timezone for
quiet-hour and late labeling, and defers delivery when the source is unavailable.
An event write with an uncertain outcome is never resent: use the separately
approved `resolve_remote` read/accept command to reconcile the current provider
event. This is read-only, remains available when event writes are disabled or
the connection is read-only, and does not retry the original write.

### JWT / Authentication

| Variable | Default | Description |
|---|---|---|
| `ALGORITHM` | `HS256` | JWT signing algorithm |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `43200` (30 days) | Positive minutes. Production uses the shorter of this value and 60 minutes. |
| `REFRESH_TOKEN_EXPIRE_DAYS` | `30` | Refresh token lifetime |
| `LOGIN_TIMEOUT_MINUTES` | `15` | Counting window and lockout duration for the shared login budget |
| `MAX_LOGIN_ATTEMPTS` | `5` | Failed attempts per account before the shared lockout |
| `LOGIN_IP_MAX_ATTEMPTS` | `20` | Failed attempts per client address, across accounts |
| `MAX_WORKSPACE_MEMBERS` | `2` | People one workspace may hold across all tiers; the tier's `max_team_members` still applies, the tighter wins. Deployment-wide for the pilot — per-workspace settings are a later task |

The console, `/app/login` and `POST /api/v1/auth/login` share one budget stored in
the `login_attempts` table, so it survives a cleared cookie and applies to every
process. The table is created by revision `0111`; deploying the code without that
revision breaks login. These settings are not a substitute for a password policy
or for provider-side rate limiting.

### Password Policy

| Variable | Default | Description |
|---|---|---|
| `PASSWORD_MIN_LENGTH` | `8` (6 in dev) | Minimum password length |
| `PASSWORD_REQUIRE_UPPERCASE` | `true` | Require uppercase letter |
| `PASSWORD_REQUIRE_LOWERCASE` | `true` | Require lowercase letter |
| `PASSWORD_REQUIRE_NUMBERS` | `true` | Require digit |
| `PASSWORD_REQUIRE_SPECIAL` | `false` | Require special character |

### Rate Limiting

| Variable | Default | Description |
|---|---|---|
| `CHANGE_PASSWORD_RATE_LIMIT` | `5/minute` | Rate limit for the operator password change/reset endpoint |

### Admin

| Variable | Default | Description |
|---|---|---|
| `ADMIN_ENABLED` | `true` | Enable/disable sqladmin panel |

### External Platforms

| Variable | Default | Description |
|---|---|---|
| `VK_APP_ID` | `None` | VK application ID |
| `VK_SERVICE_KEY` | `None` | VK service token (L1) — console "Сервисный ключ доступа" |
| `VK_CLIENT_ACCESS_KEY` | `None` | Legacy client-secret resolver setting; current VK ID exchange does not send it. Retained for compatibility, not required by this implementation. |
| `VK_REDIRECT_URI` | *(empty)* | Optional full callback URL. Takes precedence over `PUBLIC_BASE_URL`. See [VK OAuth](#vk-oauth-endpoint-trust-boundary). |
| `TELEGRAM_BOT_TOKEN` | `None` | Telegram bot token |
| `TELEGRAM_API_ID` | `None` | Telegram API ID (L2 MTProto) |
| `TELEGRAM_ACCOUNT_RUNTIME_ENABLED` | `false` | Default-OFF queued personal collection; separate rollout approval required |
| `TELEGRAM_API_HASH` | `None` | Telegram API hash (L2 MTProto) |
| `TELEGRAM_ADMIN_CHAT_ID` | `None` | Fixed operator-alert catalog only; no workspace/digest fallback |
| `TELEGRAM_OWNER_IDS` | `""` | Telegram user IDs eligible for owner bootstrap; existing membership and runtime authorization are separate |
| `TELEGRAM_DIGEST_CHANNEL_ID` | `""` | Deprecated; ignored by digest delivery (use workspace bindings) |
| `MAX_BOT_TOKEN` | `None` | MAX bot access token |
| `MAX_API_URL` | `https://platform-api2.max.ru` | MAX API base URL |
| `MAX_OWNER_ID` | `""` | MAX user ID allowed to chat with the agent |
| `MAX_CHANNEL_ID` | `""` | Deprecated; ignored by digest delivery (use workspace bindings) |

### Tenancy

| Variable | Default | Description |
|---|---|---|
| `CREDENTIALS_KEY` | `None` | Fernet master key for encrypting personal (`user_credentials`) secrets. **Never commit.** |
| `DEFAULT_TENANT_SLUG` | `owner` | Slug of the bootstrap (owner) workspace |

### Personal data (P13-T02)

| Variable | Default | Description |
|---|---|---|
| `PII_ENCRYPTION_KEYS` | `None` | Ordered Fernet keys for personal-data columns; **first = active**. Never `CREDENTIALS_KEY`. Rotation: [PII_PROTECTION](PII_PROTECTION.md). |
| `PII_INDEX_KEY` | `None` | urlsafe-base64 HMAC-SHA256 key for blind indexes; **kept stable** (rotating it needs an approved index rebuild). |

### Scheduler

| Variable | Default | Description |
|---|---|---|
| `SCHEDULER_ENABLED` | `true` | Enable/disable the scheduler loop |
| `SCHEDULER_POLL_SECONDS` | `30` | How often the scheduler checks for due schedules |
| `SCHEDULER_TIMEZONE` | `Europe/Moscow` | Fallback timezone for cron expressions (a workspace's own timezone wins) |

### Agent

| Variable | Default | Description |
|---|---|---|
| `AGENT_MODEL` | `None` | Explicit LLMModel name, resolved inside the acting user's personal catalog: the row must be text-capable, active, on an active provider and owned by that user. A foreign or unknown name falls back to auto-resolution in the same catalog, never to another owner's model. Empty = auto-resolve. |
| `AGENT_HISTORY_LIMIT` | `20` | Soft replay boundary in rows, aligned to user turns |
| `AGENT_CONTEXT_LIMIT` | `131072` | Estimated input plus reserved output. Text uses UTF-8 bytes including JSON overhead, images use the maximum supported vision estimate. A smaller known model window wins. |
| `AGENT_MAX_ITERATIONS` | `6` | Max tool-call rounds per user message |
| `AGENT_DAILY_COST_LIMIT` | `5.0` | USD cap for agent + digests combined per UTC day |
| `AGENT_MAX_TOKENS` | `1024` | Reply size cap for agent chat |
| `AGENT_TEMPERATURE` | `0.4` | Temperature for agent chat completions |

### Background Jobs

| Variable | Default | Description |
|---|---|---|
| `JOB_MAX_ATTEMPTS` | `3` | Max retry attempts for a job |
| `JOB_RETRY_BACKOFF_SECONDS` | `300` | Base backoff in seconds; actual = `backoff * 2^(attempts-1)` |

### Data retention

| Variable | Default | Description |
|---|---|---|
| `DATA_RETENTION_MONTHS` | `1` | Calendar months to keep analysis results (`ai_analytics`) and unanalysed raw content (`collected_items`). The daily `prune` task deletes older rows in each workspace, measured by last write, not publication date. Minimum `1`; startup fails on `0` or a non-integer. |

### Collection freshness

| Variable | Default | Description |
|---|---|---|
| `SOURCE_STALE_HOURS` | `24` | Hours after which an **active** source whose `last_checked` is older (or absent) is reported as stale on `/app/sources`: a banner counts them and each row is marked «устарел» or «не проверялся». Read-only — it never triggers a collection or changes a source. The same window is used by `SourceManager.get_sources_for_monitoring`. Minimum `1`; startup fails on a non-positive value. A source that was never checked is counted separately, so "older than N hours" is never claimed for it. |

Kept regardless of age: analyses referenced by a bot action, the LLM attempt
journal (`llm_attempts`, accounting evidence), and job rows with an operational
budget stop or unconfirmed outcome. Finished job history keeps its own `days`
budget (default 7). Deleted rows cannot be restored from the application; there
is no export or offboarding flow yet. Lowering the value takes effect at the next
`prune` run, so back up first if older history matters.

### LLM

| Variable | Default | Description |
|---|---|---|
| `LLM_REQUEST_DELAY` | `3000` | Delay in ms between LLM requests (rate limit) |
| `LLM_DEFAULT_TIMEOUT` | `90.0` | Request timeout in seconds |
| `LLM_DISPATCH_SEAM_ENABLED` | `false` | Strict LLM dispatch seam ([contract](LLM_DISPATCH_CONTRACT.md)). Default `false` runs the compatibility adapter: same responses, journal, accounting and fallback order, no reservation and no denial. `true` denies every provider attempt before HTTP until P21-T13…P21-T16 inject the grant, rate, admission and settlement foundations; it never falls back to the legacy path. |

### Logging

| Variable | Default | Description |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Python logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL) |
| `LOG_DIR` | `~/.social-media-ai/logs` | Writable directory for rotating `app.log`; absolute path required (`~` is expanded) |

File logging remains enabled. Importing the application logger creates `LOG_DIR`
and opens `app.log` (10 MiB rotation, five backups), but never creates `./logs`
or writes into the installed package. The service user's home directory is used
by default on every platform. Containers/services that previously collected
`./logs` must set `LOG_DIR` to an absolute writable mounted directory and update
their log collection configuration. An unwritable directory fails explicitly;
there is no silent fallback to CWD. Static files and both template roots resolve
relative to the installed Python modules, not the process working directory.

### Outbox attachment spool

Rendered DOCX/PDF attachments are transient: they exist from render until
dispatch plus a TTL, then are deleted. They are never stored in PostgreSQL —
long-term files stay in the tenant's own cloud or local store, and an S3 source
is a planned connector (D9, R-18), not a second byte store of ours.

| Variable | Default | Description |
|---|---|---|
| `ATTACHMENT_STORAGE_DIR` | system temp dir + `social-media-ai-attachments` | Absolute spool directory, expanded from `~`; 0o700 directories and 0o600 files are enforced. Keep it outside the static web root |
| `ATTACHMENT_MAX_FILE_BYTES` | `5242880` (5 MiB) | Per-attachment cap, checked before anything is written |
| `ATTACHMENT_MAX_TOTAL_BYTES` | `10485760` (10 MiB) | Per-item attachment set cap; must not be below the file cap |
| `ATTACHMENT_SPOOL_TTL_SECONDS` | `900` | Minimum 60. Files older than this are removed on the next sweep |

The spool is local to one host: delivery runs on the process that wrote the
file, or the directory lives on a shared volume. `app/services/attachments/`
owns it; `tests/attachments/test_attachment_spool_unit.py` covers the bounds,
the privacy model and the restart path (a file plus its digest survive a crash,
so the next dispatch rechecks the hash instead of re-rendering).

---

## Key Generation

### SECRET_KEY

```bash
python -c "from secrets import token_urlsafe; print(token_urlsafe(64))"
```

### CREDENTIALS_KEY (Fernet)

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### PII keys (P13-T02)

`PII_ENCRYPTION_KEYS` uses the same Fernet generator per key, comma-separated with
the active key first; `PII_INDEX_KEY` is an independent 32-byte secret:

```bash
python -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
```

Neither value may equal `CREDENTIALS_KEY`. Contract, rotation and what stays
searchable: [PII_PROTECTION](PII_PROTECTION.md).

---

## Configuration Precedence

1. Environment variables (highest priority)
2. `.env` file
3. Default values in `Settings` class

Extra variables in `.env` are ignored (`extra="ignore"`).

Programmatic constructor values retain Pydantic's precedence above environment
variables. The import-time `load_dotenv()` compatibility behavior is unchanged;
no nested env prefixes or renamed keys are introduced.

`Settings.database`, `.security`, `.collection` and `.llm` return fresh frozen
subsystem snapshots. Their fields are projections of already-resolved flat
settings, not new env/default declarations. Secret-bearing view fields use
`SecretStr` and require explicit `.get_secret_value()` at an execution boundary.
Views intentionally exclude tenant plans, member ceilings and billing policy.

For logs/diagnostics use `settings.safe_dict()`, not `model_dump()` or the raw
flat secret attributes. Sensitive fields are hidden from Settings repr; legacy
attribute types and `model_dump()` semantics remain compatible (and therefore
are **not** a safe logging API). The existing payment secret remains excluded
from dumps. Do not persist or expose unwrapped secret values.


---

## Platform credentials

Two kinds of secret, resolved by `app/services/social/credentials.py`:

- **VK personal L2 secrets** (`user_token`) live in the `user_credentials` table, keyed by
  `users.id`, encrypted with Fernet under `CREDENTIALS_KEY`. Manage via CLI:
  ```bash
  python -m cli.main credentials oauth vk --user <id> --tenant owner
  python -m cli.main credentials list --user <id>
  python -m cli.main credentials test --user <id>
  ```
- **Telegram personal sessions** use the bounded connector-account login/recovery
  UI/API, one encrypted personal authorization and explicit independent workspace
  grants/source selections; no old-vault or environment session import/fallback.
  `TELEGRAM_ACCOUNT_RUNTIME_ENABLED=false` is the default and rollout hold.
  See [account reuse and recovery](../connectors/CONNECTOR_ACCOUNT_REUSE.md) and the
  [personal-session isolation contract](../connectors/TELEGRAM_SESSION_SECURITY.md) — sessions
  are still stored per user, not per workspace, so do not present that slice as
  workspace isolation.
- **Application / infrastructure config** (VK `app_id`, `client_secret`,
  service token; Telegram/MAX bot tokens) is one-per-deployment and read from
  the **environment** (`.env`), not from the DB.

See also: [COLLECTION.md](../connectors/COLLECTION.md) — Credential vault.


## Notification recipient boundaries

`TELEGRAM_ADMIN_CHAT_ID` is used only by the fixed operator-alert catalog, not
as a fallback for workspace notifications. Keep it in deployment configuration
for an operator-only chat. A workspace messenger send needs an explicit active
owned binding and workspace context (or an explicitly selected trusted operator
workspace). Report/trend helpers without a recipient fail closed.

The legacy `send_critical_alert` signature discards title/message/error details
and emits a generic operator event. No new env variable or schema migration is
needed. These rules apply to the notification service, not to the independently
reviewed digest transport. See [notification contract and setup impact](../business/NOTIFICATIONS.md).


## VK OAuth endpoint trust boundary

The connector catalog supplies the authorize and token URLs; deployment policy `VK_OAUTH_ALLOWED_HOSTS`
(default `id.vk.ru`) is a comma-separated list of **exact hostnames** trusted
to receive OAuth material. Authorize and token endpoints must use HTTPS on port
443 and match the allowlist; redirects are not followed. A reviewed custom
proxy must be explicitly allowlisted before use, so existing custom endpoints
may be refused after this security change until an operator configures them.
Only allow hosts under the operator's control and review DNS/egress policy; this
is not a DNS-pinning or compromised-host defense.

With `PUBLIC_BASE_URL=https://example.org`, register exactly
`https://example.org/api/v1/social/callback` in VK ID. Leave `VK_REDIRECT_URI`
unset unless the registered external URL differs. Both authorization and code
exchange use the same deployment settings. If both values are blank, only
development defaults to `http://localhost/api/v1/social/callback`. Other environments
reject VK OAuth before sending a request. The callback must be
HTTPS except exact localhost/loopback HTTP in `ENVIRONMENT=development`. The
operator must verify that the configured callback exactly matches the provider's
registered callback; local validation cannot query or prove that registration.
Rejected configuration produces no OAuth HTTP request. During refresh a rejected
preflight releases its own unsent claim; network/ambiguous failures remain
fenced and need reauthorization. Never enter tokens or secrets into hostnames.

## Shared platform configuration

Migration 0165 removed `Platform.params`. The connector catalog in
`app.integrations.catalog` owns VK and Telegram endpoints. The platform row
controls availability. VK callback configuration is described above.

### Migration 0120 and rollback

Before applying to a working schema, back up the database and validate 0120 on
`test_schema`; production/public application still needs separate authorization.
Current schema has no Platform user/tenant ownership column. Legacy per-user-like
variants are multiple names with the same type; migration groups them by type,
retains the lowest ID and remaps source foreign keys without changing source IDs.
Non-conflicting JSON objects are merged recursively, preserving custom values.
A duplicate's explicit inactive status keeps the shared record inactive.

Conflicting values (including nested values), differing public URLs, unknown
foreign-key references or colliding `(tenant, platform, external_id)` source
identities abort before writes. Reconcile explicitly and retry; no silent
last-user-wins merge, secret printing or automatic source deletion occurs.
The original records and source mapping are retained as inert reserved
`params._migration_0120` rollback evidence, never consulted by runtime clients.
Do not edit this reserved key. Downgrade restores exact records/references only
when config and source identities still match the migration snapshot; otherwise
it refuses destructive rollback and requires a reviewed export/reconciliation or
backup restore. Empty-catalog rollback also requires a backup.

Migration 0120 used `VK_OAUTH_BASE_URL` and `VK_REDIRECT_URI` to fill missing
legacy values. Existing JSON won during that migration. Only `VK_REDIRECT_URI`
remains a runtime override after 0165.

## Credential-key rotation (reviewed maintenance only)

`CREDENTIALS_KEY` protects personal vault entries (including VK access and
refresh), workspace connection secrets, personal connector authorizations and
personal LLM-provider API keys.
Changing the environment key alone makes existing ciphertext unreadable.
The rotation utility covers all supported stores in a single PostgreSQL
transaction; it is not an automatic deploy step. Personal authorization bundles
are rotated once, not copied into each workspace grant; temporary encrypted login
material is included. Encrypted 1C query questions are rewrapped in the same
transaction; NULL questions and empty disconnected/revoked placeholders are preserved.
The supported reviewed migration generations and exact store/layout fences are
defined in `scripts/ops/rotate_credentials_key.py`;
unknown/future/multiple heads or a store layout that does not match the head are refused rather than silently
omitting an encrypted store.

LLM owner/ref custody, accepted credential-version evidence and destination
validation are defined in [CREDENTIAL_BOUNDARY](CREDENTIAL_BOUNDARY.md).

A live dry run or apply needs separate owner approval. Prepare and verify a
restorable encrypted database backup and retain the old key securely; decide
backup retention separately because old database pages/backups can contain
legacy plaintext refresh tokens. Stop **all** application writers and keep them
stopped through the configuration switch. Confirm the actual mounted storage
roots of every stopped instance (including the application working directory
and temporary directory if defaults are used). `--attachment-storage-confirmed`
is a separate mandatory operator assertion for both dry run and apply; do not
point the utility at an empty substitute directory. Supply the current `CREDENTIALS_KEY`
and the replacement `P12T14_NEW_CREDENTIALS_KEY` through protected environment
configuration, not command-line arguments, chat, logs or version control.

With the correct, explicitly authorized database and schema selected, the
following dry run locks the relevant tables and verifies that every stored
ciphertext can be read using the old key; it makes no changes:

```bash
python -m scripts.ops.rotate_credentials_key --target-approved --writers-stopped --attachment-storage-confirmed
```

Only after the owner approves apply and the backup and stopped-writer checks:

```bash
python -m scripts.ops.rotate_credentials_key --target-approved --writers-stopped --attachment-storage-confirmed --backup-confirmed --apply
```

The program scans the effective attachment storage without modifying it.
It refuses retained note attachment rows, any file or orphan in the configured
shared attachment volume (or the default note, outbox-spool and image-draft roots),
unreadable or symlinked storage, apart from empty directories and empty spool lock
files. Drain transient work normally before rotation. Durable note attachments
require a separately reviewed re-encryption/recovery procedure; never delete them
to make this command pass. Private-result purge approval does not waive this fence.
For multiple local storage instances, independently confirm all roots are inspected
and empty, or do not rotate.

The program fails closed on a missing database guard, old revision, malformed or
wrong key, empty required secret or unreadable ciphertext. At 0015, the deliberately empty, inactive consumed VK OAuth attempt is exempt;
identical workspace connection ciphertexts retain their shared generation across
key rotation, while independently encrypted grants stay distinct. It never prints key,
plaintext or ciphertext values. It locks with a bounded wait and updates all
known stores together; a failed transaction rolls back. After a successful
commit, keep writers stopped while securely installing and verifying the new key
on every application instance before restart. If commit outcome is unknown, do
not retry blindly or restart: have the authorized operator determine which key
can read the vault and use the reviewed backup/forward-recovery plan. Rotating a
key does not remove plaintext from previous database pages or backups.

### Private file results during credential-key rotation

At the combined 0128 head, the dry run reports private consent mounts, attempts
and retained results. Apply refuses if private mounts exist unless the operator
explicitly approves `--private-results-purge-approved` in addition to the backup
and stopped-writer flags. This clears private consent and purges compact results
using the normal invalidation fence; originals/catalog metadata remain. It is
not result re-encryption. An error rolls back credential changes and purge in the
same transaction. Users must grant consent again and perform a fresh read.
Never change the environment key alone or disable the revocation triggers.

## API schema publication

`API_DOCS_ENABLED` is an optional boolean controlling `/docs`, `/redoc` and
`/openapi.json`. Unset enables them only in development/test/testing; production
and unknown `ENVIRONMENT` values default off. Explicit true/false overrides the
default. It never changes endpoint authentication or membership requirements.
See [business API conventions](API.md#business-modules) for the opt-in router and
schema contract. Offline `app.openapi()` generation remains available.


### Task run history

`TASK_RUN_HISTORY_LIMIT` (default `10`, range `1..100`) bounds the task management
run history and retained terminal run details. On terminal settlement, older
admitted inputs, checkpoints and run result details are compacted. Active and
unknown-outcome runs remain intact; minimal run receipts and Jobs retain identity
for idempotent admission, usage accounting and audit. Independently stored collected
content, analysis, digests and billing records follow their own retention policies.
The setting takes effect as runs settle, a new overlap is recorded, or the scheduler
performs its bounded periodic catch-up for old tasks. Expired Job payload/results
are compacted too; Job identity, status, timestamps and accounting fields remain.

A scheduled task's deadline is the inclusive final execution boundary. A date-only
deadline covers the whole day in the task timezone. Without a deadline the cron
continues until paused or completed. Exhausted schedules complete after active runs
settle; an unknown outcome requires reconciliation. Pausing always disables future
scheduled admission. Resume revalidates and arms an eligible published schedule.
Completed tasks can change their deadline, then explicitly return to work. Default
task and Today lists show completions only on their completion day in workspace
timezone; the completed filter provides older history.
