# Deployment Guide

## Test server quick start

**Keeping the existing site and data? Start with 1. For a separate empty test
site choose 4.** Leave the old instance and its volume intact. Never run Initial,
reset, stamp or a generic upgrade against the old database as a diagnostic.

From the root of a trusted Git checkout of the approved release on the test host,
use an interactive SSH terminal, Python 3.10+ and Node.js with npm/npx. Use a
separate checkout from the running site. Check the commit with `git rev-parse HEAD`.

```sh
npx --offline --yes ./scripts/ops/upgrade-cli
```

This runs local code without downloading an npm package. Without Node use
`python3 -m scripts.ops.deploy_menu`. The menu is in Russian. It performs one
action per invocation. Run it again for the next step. Empty input exits at
the main menu. Never enter passwords or connection strings in the menu.

| Choice | Action | What happens |
| --- | --- | --- |
| 1 | Диагностика | Read-only PostgreSQL probe. Use the decision table below. |
| 2 | Репетиция | Back up a supported historical database and run the migration on a private restore. |
| 3 | Обновление БД | Repeat the rehearsal. Type the exact displayed target to commit, or press Enter to cancel. |
| 4 | Отдельный стенд | Check Docker and show the plan. Enter exits. Type `СОЗДАТЬ` to install. |
| 5 | Продолжить | Check Docker, then type `ПРОДОЛЖИТЬ` to resume a recorded, interrupted installation. |

### Existing site with saved data

For **1**, install `psql` and select an explicit section in your protected
`~/.pg_service.conf` or supply its file path. Example for a Unix socket,
using placeholders for the actual socket, database and role:

```ini
[partner-test]
host=/var/run/postgresql
port=5432
dbname=example
user=operator
```

Use local authentication or a private passfile. TCP requires `sslmode=verify-full`
and working certificate verification. Enter the section, database and confirmed
schema. Optionally provide the old deployed Git SHA or immutable image digest.
Share only the resulting JSON. Direct equivalent:

```sh
python3 scripts/ops/preflight_db_upgrade.py --service partner-test --database example --schema public
```

| Result | Next step |
| --- | --- |
| `HISTORICAL_0191` | Already current for this release. Keep the historical graph. Skip 2 and 3. |
| `REHEARSE_0191` | For `public` only, follow [host prerequisites and recovery](#upgrade-an-existing-database-from-0190-to-0191), then 2 and 3. |
| `INITIAL_PROFILE_ONLY` | Keep this database on the [Initial profile](#initial-profile). Do not rerun the installer. |
| Other `REHEARSE_*` | Stop. Older versions need a separately reviewed transition on a restored copy, possibly including T101 retirement. |
| `HOLD_*`, `PROBE_FAILED`, missing or unexpected response | Stop. Check target, permissions and migration history before any writes. |

Exit 0 only identifies a route. Exit 1 means probe failure, 2 means HOLD or
invalid arguments. Without a service file, collect the following in the old
site's existing session after confirming the schema, then arrange the full probe.

```sql
BEGIN READ ONLY;
SHOW server_version;
SELECT version_num FROM public.alembic_version ORDER BY version_num;
ROLLBACK;
```

**2 and 3 use the project's POSTGRES_URL on the database host.** They do not
reuse the connection from 1. Confirm the same database, original keys and
release before continuing. Each creates a sensitive archive. Keep writers off
for 3. These options update the database only. They do not deploy an application
image or change traffic. Use the site's approved deployment procedure for that
step. Before switching traffic verify a restorable backup, readiness, HTTPS
login, owner permissions, retained records and decryption with the original
keys on an isolated copy. Keep background jobs and external delivery disabled.

### Separate clean test site

Use **4** with local Docker Engine 28+, Compose 2.20+, Buildx and an approved
HTTPS origin. The installer builds the committed code, creates a dedicated
Compose project, PostgreSQL 16 UTF8 volume, Redis, API and Nginx. It prompts
for the first owner in the terminal. Only the relay publishes a loopback port.
No production credentials, old volumes, scheduler or provider setup are needed.

Direct plan check, replacing the example URL:

```sh
python3 scripts/ops/install_test_vps.py --public-url https://test.example.com --dry-run
```

After reviewing the plan, omit `--dry-run` to install. Use `--port` for a different
free local port, `--rootless` for a rootless daemon and `--build-ca /path/to/approved-ca.pem`
only for a trusted build CA outside the checkout. Preserve the printed private
state directory on this host. If interrupted after target recording, use **5**
or `--resume` with the identical checkout, Docker mode, URL, port and state directory.
Omit the build CA on resume. If the identity check fails, stop and inspect the
recorded state. Never repurpose an existing volume.

Verify `curl -fsS http://127.0.0.1:18080/readyz` with the chosen port. Arrange
restricted DNS, TLS and reverse proxy access separately. Verify HTTPS login and
a saved test note after restart. The local rehearsal used emulated Docker
commands with real services. Verify the actual engine, images and port isolation
on the intended host. The menu does not authorize production rollout.

## Deployment scope

> **Status:** repository deployment assets are prepared; VPS/runtime acceptance remains unrun.
> Observation/recovery runbook: [PR #27](https://github.com/Starck43/social-media-ai/pull/27), MERGED as `0234c21`; source baseline `10212b5e`.
> GitGuardian and Kilo passed for head `a874ada`; eight tabletop cases remain unexecuted.
> It is documentation, not executed recovery, staging acceptance or deployment.

During an incident start at [Observation and conservative recovery](#observation-and-conservative-recovery),
not installation/bootstrap/update commands. Starting or restarting a process can
write data or cause external effects. The root [Compose](../../docker-compose.yml)
is a legacy `web:3000` sketch and is not the supported Python service stack. The
supported Python profiles are the isolated staging and production Compose files
described below; migrations are explicit deployment steps, not API startup
commands. Do not run old examples as a supposedly read-only migration diagnostic.

## Choose the correct startup path

- [First installation on an empty database](#first-installation-on-an-empty-database)
- [Upgrade an existing database from 0190 to 0191](#upgrade-an-existing-database-from-0190-to-0191)

There is **no supported `dev` deployment profile for a server**. Use the isolated
`staging` profile for remote pre-release validation; production is a separate,
explicitly gated rollout. [Deployment methods](#deployment-methods-first-install-and-routine-updates)
maps every situation — local, first staging/production install, and routine
deploys after a `master` merge — to its entry point.

### Local Python development (no Docker for the API)

If PostgreSQL and Redis are already running and `.env` is configured, run the
API directly from the repository root with the project's Python 3.14+ environment:

```bash
python app/main.py
```

With a virtual environment, use its interpreter (for example,
`.venv/bin/python app/main.py`). This single command starts the API/web process;
`DEBUG=true` enables Uvicorn's reload watcher. `HOST` and `PORT` come from `.env`
(defaults `0.0.0.0:8000`; set `HOST=127.0.0.1` to listen only on this machine).
DOCX export needs no native renderer. PDF export requires WeasyPrint's Pango and
HarfBuzz native libraries plus Cyrillic-capable fonts; see the
[WeasyPrint system requirements](https://doc.courtbouillon.org/weasyprint/v66.0/first_steps.html#debian-11).
The process uses the existing PostgreSQL and Redis services; it does not start
them. It also does not start the separate scheduler/worker/messenger runtime.
When that runtime is needed, start exactly one owner with `python -m app.runtime`.

On API startup, `init_db()` validates the configured PostgreSQL schema and
required runtime guards without creating tables, applying migrations, or seeding
catalogs. Prepare the schema with the migration profile supported by the selected
image before starting Uvicorn.

On a fresh local database, seed the catalogs and create the first owner once,
before opening `/register`:

```bash
.venv/bin/python -m scripts.setup.first_install
```

The command prompts for the owner username, e-mail, workspace name and password
on an interactive terminal. Registration only works after the platform `user`
role exists; a fresh install without this step answers "roles are not configured".

### Local Docker alternative

For an isolated developer workstation, the checked-in development Compose sketch
can start the local PostgreSQL/API services:

- **Local development only:** `docker compose -f docker/docker-compose.yml up -d --build`.
  The API container runs `alembic upgrade head` before Uvicorn and publishes
  port `8000` on all host interfaces. Do not use it on a shared server. The
  explicit `-f` is essential: unqualified `docker compose` selects the root
  legacy `docker-compose.yml` (`web:3000`), not the Python stack. This profile
  does not start `app.runtime` or Redis.
- **Server staging:** after provisioning a private `.env.staging` and logging in
  to GHCR, use an immutable image digest:

  ```bash
  IMAGE='ghcr.io/starck43/social-media-ai@sha256:<replace-with-64-hex-digest>'
  bash scripts/ops/deploy_vps.sh staging "$IMAGE"
  ```

  The wrapper waits for PostgreSQL/Redis, stops the API for one explicit Alembic
  upgrade, seeds the fixed catalogs, bootstraps the first owner only on a truly
  empty database, recreates the API and proxy, and checks `/readyz` on loopback
  port `18000`. Staging is API-only; it does not start the runtime profile. Run
  the first deploy from an interactive SSH terminal so the owner prompt is
  reachable; see [First installation on an empty database](#first-installation-on-an-empty-database).
- **Approved manual production rollout:** only after the backup, schema-review,
  production-approval, host and recovery gates below are satisfied, set the image
  to the exact immutable digest and run:

  ```bash
  IMAGE='ghcr.io/starck43/social-media-ai@sha256:<replace-with-64-hex-digest>'
  PRODUCTION_MIGRATIONS_APPROVED_IMAGE="$IMAGE" \
  APP_IMAGE="$IMAGE" \
  bash scripts/ops/deploy_vps.sh production "$IMAGE"
  ```

  The wrapper rejects a missing/mismatched image approval, creates a protected
  local database snapshot, stops the API and only an already-running runtime,
  applies one Alembic upgrade, recreates API/proxy and checks `/readyz` on loopback
  port `8226`. The runtime stays stopped if it was stopped before the rollout.
  Routine GitHub deployment runs only for an approved `master` push after the
  required repository gates and protected `production` Environment approval;
  `dev` pushes and pull requests do not deploy. Runtime is an optional, separate
  profile; do not enable it until P6-T01 and owner approval are complete.

The repository assets are prepared, not a live server instruction: no VPS was
accessed or changed while reviewing these commands. The historical development
and systemd sketches later in this file are not current installation procedures.

### One-command self-host install (fresh VPS)

For a person who receives the repository link and installs on their own server,
the supported sequence above is wrapped in one interactive command. It defaults
to the production profile because staging deliberately keeps the scheduler off:

```bash
sudo apt-get update && sudo apt-get install -y git python3
# Docker Engine + Compose v2 must be installed and working (`docker compose version`).
git clone https://github.com/Starck43/social-media-ai.git /opt/social-media-ai
cd /opt/social-media-ai && git checkout master

python3 scripts/ops/selfhost_install.py --public-url https://app.example.com --dry-run
python3 scripts/ops/selfhost_install.py --public-url https://app.example.com
```

The installer refuses an already-configured host, a missing Docker/Compose, and a
non-interactive shell. On a fresh host it:

1. resolves the published image from the checked-out commit (`sha-<HEAD>`) or an
   explicit `--image` tag/digest, and pins the immutable digest;
2. generates `SECRET_KEY`, `CREDENTIALS_KEY` and `POSTGRES_PASSWORD`, and writes
   `.env.production` with mode `600` (a free Docker subnet is picked when the
   documented one is taken);
3. starts PostgreSQL/Redis, applies the Alembic head and runs
   `scripts.setup.first_install`, which prompts for the first owner's username,
   e-mail, workspace and password on the terminal — the password is never a
   command-line argument, environment value or file;
4. runs `scripts/ops/deploy_vps.sh production` and checks `/readyz` on loopback
   port `8226`.

Use `--runtime` to start the `app.runtime` profile after the install so scheduled
searches and digests run; without it the API works but scheduled work stays off.
On production this flag is an explicit decision by whoever owns that host: the
runtime profile stays gated by P6-T01 and owner acceptance elsewhere, and
`DATA_RETENTION_MONTHS=1` makes retention irreversible once it runs.
`--target staging` installs the validation profile instead (requires
`--public-url`, no scheduler, one-month retention). `--resume` continues an
interrupted install that already wrote its env file; it refuses a completed
install so that backups and migrations keep going through the reviewed wrapper.
`--dry-run` prints the plan and the exact image reference without touching the
host.

The command never prints or stores the owner password and does not replace the
wrappers: the installer runs the initial `alembic upgrade head` before the owner
prompt, then `deploy_vps.sh` repeats it as a no-op head check and keeps the
backup, image-approval and readiness sequence. Nginx/TLS is still a separate host
step; see [the host-vhost example](../../nginx/vps-sites.conf.example).

## Deployment methods: first install and routine updates

Pick the method by the situation; the wrappers and image rules underneath are the
same:

| Situation | Method | Entry point |
| --- | --- | --- |
| Local workstation | Python process against local PostgreSQL/Redis | `python app/main.py` |
| Fresh VPS, first production install | one-command installer | `python3 scripts/ops/selfhost_install.py` |
| Fresh VPS, first staging install | one-command installer, staging target | `python3 scripts/ops/selfhost_install.py --target staging --public-url https://stage.example.com` |
| Routine release on a host managed by GitHub Actions | merge to `master`, CI builds, gated deploy job | push to `master` |
| Routine release on any host, or a deploy the CI job does not cover | manual wrapper with a pinned digest | `deploy_vps.sh <target> <image@sha256:...>` |
| Staging refresh from the same candidate build | manual wrapper with the `master` digest | `deploy_vps.sh staging <image@sha256:...>` |

The installer is a **first-install** tool only: it refuses an existing
`.env.<target>` or `.deployed-image.<target>` and a completed install under
`--resume`. Every later rollout uses `deploy_vps.sh`, which keeps the lock,
snapshot, migration, image-approval and readiness sequence. Never delete the env
file or run the installer again to "update": `CREDENTIALS_KEY` protects stored
provider tokens, and a new key makes them unreadable.

### Which branch feeds which environment

- `dev` is the integration branch. Pushing to `dev`, a feature branch or a pull
  request builds and deploys nothing; changes reach a server only after they are
  on `master`.
- `master` is the only branch whose pushes build the image. Each commit is
  published as `ghcr.io/starck43/social-media-ai:sha-<full commit sha>`; the
  deploy step pins the immutable `@sha256:` digest of that build.
- **staging** is an environment, not a branch: there is no `stage`/`staging`
  branch and the workflow does not deploy staging. The staging host runs the
  image built from an approved `master` commit, deployed manually with
  `deploy_vps.sh staging`.
- **production** runs the same candidate image after the production gates and
  the protected Environment approval. A build is promoted staging → production,
  so what was verified is exactly what is released.

If a `stage` branch is introduced later, it needs an explicit workflow entry and
its own gates; nothing in this repository deploys such a branch today.

### First install: production

On the VPS, clone into the directory the host will keep using. A host driven by
the GitHub deployment job must use the fixed `VPS_DEPLOY_DIR`,
`/opt/social-media-ai/production`; a standalone third-party host may use any
path.

```bash
git clone https://github.com/Starck43/social-media-ai.git /opt/social-media-ai/production
cd /opt/social-media-ai/production
git checkout master
python3 scripts/ops/selfhost_install.py --public-url https://app.example.com --dry-run
python3 scripts/ops/selfhost_install.py --public-url https://app.example.com --runtime
```

The command prepares `.env.production`, pins the digest of the checked-out
commit, migrates, asks for the first owner on the terminal and runs
`deploy_vps.sh production`. This is the only step that creates the owner. Add
`--runtime` only when the host is allowed to run scheduled work (P6-T01 and the
irreversible retention warning above).

### First install: staging

```bash
git clone https://github.com/Starck43/social-media-ai.git /opt/social-media-ai/staging
cd /opt/social-media-ai/staging
git checkout master
python3 scripts/ops/selfhost_install.py --target staging --public-url https://stage.example.com --dry-run
python3 scripts/ops/selfhost_install.py --target staging --public-url https://stage.example.com
```

Staging requires `--public-url`, never starts the scheduler, keeps one-month
retention and runs against its own database volume. It is the place to verify a
`master` build before production; do not copy production keys, tokens or `.env`
into it.

### Routine deploy after merging to `master` (GitHub-managed host)

1. Merge the reviewed change into `master`. The `validate-config` and
   `build-and-push` jobs run without any server access and publish the commit
   tag.
2. Production deploy runs only when all of these hold:
   `PRODUCTION_DEPLOY_ENABLED=true`, `PRODUCTION_BACKUP_READY=true`,
   `PRODUCTION_MIGRATIONS_APPROVED_SHA` equal to the full `master` commit SHA,
   and the `production` Environment approval is granted. The job copies only
   Compose/Nginx/operations support files and runs the wrapper with the build
   digest; env files stay on the host.
3. Leave the gates off while validating: the image is still built, the deploy
   step is skipped, and the host is untouched. A skipped deploy is the expected
   result, not a failure.
4. Promote to production only after the same digest passed staging. To roll
   forward staging, use the manual staging command below, because the workflow
   has no staging deploy job.

### Manual deploy or update on any host

Use this for a self-hosted VPS without Actions, for staging, or for a deploy the
gates intentionally skip. First record the current digest (it is the rollback
reference):

```bash
cat .deployed-image.production   # or .deployed-image.staging
```

Then update the checkout and the image, and run the wrapper with the resolved
digest and the explicit production approval:

```bash
git fetch origin master && git checkout master && git pull --ff-only
IMAGE_TAG="ghcr.io/starck43/social-media-ai:sha-$(git rev-parse HEAD)"
docker pull "$IMAGE_TAG"
IMAGE_REF="$(docker inspect --format '{{index .RepoDigests 0}}' "$IMAGE_TAG")"

PRODUCTION_MIGRATIONS_APPROVED_IMAGE="$IMAGE_REF" APP_IMAGE="$IMAGE_REF" \
  bash scripts/ops/deploy_vps.sh production "$IMAGE_REF"
```

For staging, run the same pull/digest commands and `deploy_vps.sh staging
"$IMAGE_REF"`; the staging wrapper needs no production approval variable. A
routine deploy never prompts for the owner and never changes accounts. The
wrapper creates the protected production snapshot, stops the API, applies exactly
one migration, recreates API/proxy, restarts a previously running runtime and
checks `/readyz`; it fails closed and leaves the API stopped on a migration
error. The successful digest is stored in `.deployed-image.<target>`.

### Rollback

The wrapper is a forward-deploy tool, not a downgrade tool: re-running it with an
older digest still applies any pending migrations. For a bad release, first check
whether a migration ran; if it did, restore the protected snapshot (or an
authorized backup) through the separately approved recovery procedure before
redeploying the known-good digest. If only application code is at fault and the
schema is compatible, redeploy the previous digest with the same manual command.
Keep the recorded `sha256:` digests (or the host's `.deployed-image.<target>`) as
the source of the rollback target.

## Supported single-VPS topology (prepared, not provisioned)

The supported deployment target is the Python modular monolith described in
[DESIGN](../product/DESIGN.md): FastAPI serves `/app`, `/admin`, API, and health routes in
one `api` container. There is no separate Node/web or admin container. The
production Compose stack separates PostgreSQL (persistent), Redis (private,
volatile rate-limit storage), API, and an optional single `app.runtime` owner.
The runtime is an explicit `runtime` Compose profile and is intentionally not
started by deploy automation until its operational and retention gates are
accepted. `app.main` still starts its own short maintenance loop in API-only mode;
API-only does not mean a read-only process.

The host's `/etc/nginx` is the public TLS terminator. The internal Nginx
container is a private reverse proxy to the `api` service; it publishes only
`127.0.0.1:8226` for production and `127.0.0.1:18000` for staging. Install and
customize [the host-vhost example](../../nginx/vps-sites.conf.example) only after
choosing domains and obtaining a certificate. Replace every `example.invalid`
and certificate placeholder, then run `nginx -t` before reload. HTTP is redirected
to HTTPS; the ACME challenge path is left available for webroot validation.

`docker-compose.yml` at the repository root is an old `web:3000` sketch, not the
supported Python stack; it also expects an untracked root Dockerfile and claims
port 8226. Do not start it beside the new Compose projects. `nginx/default.conf`
is now the container-side proxy for the Python `api`; the root web sketch is
retained only as legacy material pending a VPS inventory/cutover.

Both Compose projects may share the VPS but must not share env files, database
volumes, Redis state, or provider credentials. Staging uses a separate named DB
volume and an internal no-egress network; only staging publishes the PostgreSQL
port, bound to loopback `127.0.0.1:55432`. Production PostgreSQL has no host port.
Staging starts no `app.runtime`; use only synthetic or approved sanitized data.
The same VPS is
not a separate failure domain. Check `DOCKER_SUBNET` on the host before first
start; choose a non-overlapping private subnet if another Docker network already
uses the documented example range.

The GitHub workflow builds the checked-in `docker/Dockerfile`, publishes a
commit-SHA tag to GHCR, and deploys the returned immutable image digest. Actions
run only on pushes to `master`; `dev` branches and pull requests execute no
workflow. A `master` push can reach production only when
`PRODUCTION_DEPLOY_ENABLED=true`, `PRODUCTION_BACKUP_READY=true`, and
`PRODUCTION_MIGRATIONS_APPROVED_SHA` equal to the full push commit SHA, then wait
for the GitHub `production` Environment approval. Configure a read-only GHCR
pull credential on the VPS; the workflow does not transmit it. Set environment
secrets for the SSH endpoint, private key and pinned `known_hosts`, plus the
environment variable `VPS_DEPLOY_DIR`. Enable required reviewers/branch restrictions in GitHub
Settings—workflow YAML cannot create those protection rules. Until those values
are configured, CI only builds the image and skips deployment.

The deployment script takes an exclusive per-target host lock and waits for DB/Redis
health. Production first creates a protected local logical snapshot, then stops
the API and any already running runtime before one explicit Alembic step; this is
not offsite disaster recovery. API/runtime stay stopped on migration failure;
inspect migration state and the snapshot before deciding recovery. Do not enable the production deployment gate until
an offsite backup and restore policy is established. Review migrations on the
approved test schema and authorize production apply separately. After migration, the API and proxy are recreated and `/readyz` is checked;
a previously running runtime is restarted only after HTTP readiness. A runtime
that was stopped stays stopped. The successful image digest is stored privately
in `.deployed-image.production` or `.deployed-image.staging` for later wrapper
commands and backups; these files are ignored and never contain credentials.
Runtime remains
off by default; the configured one-month retention is irreversible, so do not
start the runtime profile before the owner accepts P6-T01 and recovery evidence.

Owner setup still required later: create production/staging DNS records; issue a
certificate whose SANs cover both names; install the reviewed host-vhost file;
open only SSH/80/443; create private `.env.production` and `.env.staging` files
with mode 600 and separate keys; prepare the two deployment directories; configure
GitHub Environments/secrets/variables and approvals; verify the actual VPS Docker
subnets; then execute the staging install, sanitized-copy, backup/restore, and
P7-T02/P4-T01/P6-T01 proofs. No domain, host, certificate, database, or secret
was accessed while preparing these files.

## Prerequisites

- VPS with Ubuntu 22.04+ (or Debian 12+)
- 2 vCPU, 4 GB RAM minimum
- Docker Engine and Docker Compose v2
- PostgreSQL 16 container image (bundled in the prepared profiles)
- Domain name (optional, for HTTPS)

## Isolated staging Compose (prepared, not provisioned)

The standalone [`docker-compose.staging.yml`](../../docker/docker-compose.staging.yml)
profile is separate from development and uses only `.env.staging`. It runs
PostgreSQL, Redis (for the admin rate limiter), the FastAPI application, and an
internal Nginx proxy in the `social-ai-staging` Compose project with its own DB
volume. PostgreSQL and the proxy bind only to loopback (`127.0.0.1:55432` and
`127.0.0.1:18000`); containers use an internal no-egress network. The API image
uses Python 3.14. Staging does not start `app.runtime` or provider integrations.
Run one explicit Alembic upgrade before starting the API; API startup itself does
not migrate the schema.

This is repository preparation, not a provisioned host, restored database,
deploy-gated check, or staging acceptance. No production credentials or database
are supplied. For a remote host, keep the ports loopback-only and use an approved
SSH/VPN access path; public ingress/TLS and host provisioning are separate work.

### Prepare and start

1. Copy `.env.staging.example` to `.env.staging`; replace every placeholder with
   newly generated, staging-only values. Set mode `600`. Generate `SECRET_KEY`
   with `python -c 'import secrets; print(secrets.token_urlsafe(64))'`,
   `CREDENTIALS_KEY` with `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`,
   and `POSTGRES_PASSWORD` with `python -c 'import secrets; print(secrets.token_hex(32))'`.
   Use the same hex password in `POSTGRES_URL`; its host must remain `db` and
   database `social_ai_staging`. Never copy a production `SECRET_KEY`,
   `CREDENTIALS_KEY`, provider token, or `.env` into staging.
2. Validate the required keys and staging-only database target, then start the
   isolated services:

   ```bash
   cp .env.staging.example .env.staging
   chmod 600 .env.staging
   # Edit .env.staging with freshly generated values before the next command.
   bash scripts/ops/staging_compose.sh config --quiet
   bash scripts/ops/staging_compose.sh up -d --wait db redis
   # Apply one reviewed migration (the API is still stopped), then initialize the
   # fixed catalogs and, only on an empty database, the first platform owner.
   APP_IMAGE=ghcr.io/starck43/social-media-ai@sha256:<64-hex-digest> \
     bash scripts/ops/staging_compose.sh run --rm --no-deps api alembic upgrade head
   APP_IMAGE=ghcr.io/starck43/social-media-ai@sha256:<64-hex-digest> \
     bash scripts/ops/staging_compose.sh run --rm --no-deps -it api \
     python -m scripts.setup.first_install
   # Start HTTP/proxy only after the bootstrap command succeeded.
   APP_IMAGE=ghcr.io/starck43/social-media-ai@sha256:<64-hex-digest> \
     bash scripts/ops/staging_compose.sh up -d --no-deps api nginx
   bash scripts/ops/staging_compose.sh ps
   ```

   For routine releases, prefer
   `scripts/ops/deploy_vps.sh staging <immutable-image>`: it pulls the image,
   waits for DB/Redis, stops the API, runs exactly one migration, runs the same
   bootstrap command (non-interactive redeploys make no account changes), starts
   API/proxy, and checks `/readyz`. The bootstrap step is intentionally inside
   the maintenance window: a clean-database failure leaves the API stopped
   instead of exposing a half-initialized install.

   The wrapper refuses unresolved placeholders, a non-private env file,
   unexpected/provider keys, a non-staging database URL, or missing Docker.
   `config --quiet` avoids printing interpolated values.
3. Take a private logical backup at any approved checkpoint:

   ```bash
   bash scripts/ops/backup_staging_db.sh
   ```

   The script writes a PostgreSQL custom-format dump and SHA-256 manifest under
   `$HOME/.local/state/social-media-ai/staging/backups` by default (or an absolute
   `STAGING_BACKUP_DIR` outside the repository). Files are mode `600`; the
   directory must be mode `700`. It validates the archive and never prunes old
   backups. Mode bits are not encryption: store real data only on approved,
   encrypted private storage. Never commit or attach dumps/manifests to issues or
   PRs.

### First installation on an empty database

The [opt-in Initial profile](#initial-profile) creates the canonical schema
on a new, empty PostgreSQL 16 database. Its explicit CLI instructions are for an
isolated database; ordinary self-host and staging deploy scripts do not select
that profile. The historical `alembic upgrade head` through `0191` does not retire
the old schedule store on its own. Do not apply the empty-install procedure to
an existing database. See [P7-T10](../tasks/p7-t10.md) for the separately scoped
existing-database transition.

A clean install has no platform/workspace roles, no permission catalog and no
owner. The deploy runs `python -m scripts.setup.first_install` after the single
Alembic upgrade and before the API starts. Its contract:

1. Fixed role/permission catalogs are seeded idempotently on every run. This is
   what makes `/register` usable (it needs the platform `user` role).
2. It checks the `superuser` role first. When an owner exists, the command makes
   **no account or grant changes** and exits successfully — a routine redeploy
   does not prompt and does not touch existing users.
3. Only when the database has no accounts does it prompt interactively for the
   first owner's username, e-mail, workspace name and password (entered twice,
   hidden). The first account is created as the single platform `superuser` and
   becomes owner of that workspace.
4. When accounts exist but no `superuser` does, the command fails closed instead
   of guessing or promoting somebody. The API stays stopped; follow the
   [owner recovery procedure](ACCESS_MIGRATION.md#bootstrapping-the-owner-without-the-migration-p9-t06)
   under separate review.
5. A clean database reached from a non-interactive shell (CI, cron, `docker`
   without a TTY) also fails closed. Re-run the deploy from an interactive SSH
   terminal.

The owner password is read only from the terminal. It is never accepted as a
command-line argument or environment variable, never printed, and never written
to the image or a tracked file, so there is no bootstrap secret to delete after
installation. Application logs and deploy output contain only the owner's login
and a status line.

After the first login at `/app`, register other people normally and promote the
trusted one to platform `admin` from `/admin`. Only the owner (`superuser`) can
change role grants; there is deliberately no second `superuser`.

Production deploy does not run the first-install prompt. A production database
must already have its owner from the reviewed access transition, or owner
creation is an explicitly approved recovery action. Routine stage and production
redeploys never create, replace or promote an account.

If `USER_SERVICE_PLANS_ENABLED=true`, initial workspace creation needs an approved
account service-plan provisioning step first; the bootstrap refuses instead of
creating a workspace without a plan.

### Restore an approved sanitized copy

Database copying is a separate owner-approved action. Use only an approved,
privacy-reviewed/sanitized PostgreSQL custom-format dump and its matching
`.sha256` manifest, transported through an approved private channel. For a dump
received from another system, create the manifest from its containing directory
(e.g. `cd /private/path && sha256sum approved-sanitized.dump > approved-sanitized.dump.sha256`)
so it names the exact archive basename. Do not copy production encryption keys
or provider credentials; encrypted credentials in a
source dump will not be usable with the staging-only key. Start the staging DB,
then use the explicit destructive flags:

```bash
bash scripts/ops/staging_compose.sh up -d db
bash scripts/ops/restore_staging_db.sh /private/path/approved-sanitized.dump \
  --approved-sanitized-copy --confirm-overwrite-staging
```

Restore verifies the checksum and archive format before changes, saves the
current staging DB to a new protected backup, stops the API, and replaces only
the database reached through the fixed staging Compose project. The API remains
stopped afterward. Review the source Alembic revision and data scope; separately
approve and run exactly one explicit migration before starting the API. A
successful `pg_restore` is not a
restore acceptance proof: verify schema, app access, and the required operation
under [P7-T02](../tasks/p7-t02.md). Backup retention and deletion remain an explicit
operator policy.

Stop containers without deleting the staging volume with
`bash scripts/ops/staging_compose.sh down`. `down --volumes` permanently deletes the
staging database; use it only after confirming no retained staging data or
backup is needed.

### GitHub deployment workflow (prepared, gated off)

All workflows run only on pushes to `master` ([Q-13](../audit/q/q-13-workflows.md));
`dev` pushes and pull requests execute no Actions jobs. A master push publishes a
commit-tagged image to GHCR and the deploy step pins the build's content digest.
Production deploy additionally requires
`PRODUCTION_DEPLOY_ENABLED=true`, `PRODUCTION_BACKUP_READY=true`, and
`PRODUCTION_MIGRATIONS_APPROVED_SHA` equal to the full push commit SHA, then waits
for approval configured on the protected `production` Environment. The workflow
uses SSH with a pinned `VPS_KNOWN_HOSTS` secret and copies only the Compose,
Nginx, and operations support files. It does not copy environment files or pass
a registry credential to the VPS; configure a read-only GHCR pull login on the
server first. Deployment paths are fixed as
`/opt/social-media-ai/staging` and `/opt/social-media-ai/production` using the
environment variable `VPS_DEPLOY_DIR`. Deploy variables remain unset/false by
default, so preparing this workflow does not start a deployment. The workflow has
no staging deploy job: staging is rolled forward manually with the same
`master`-built digest, as described in
[Deployment methods](#deployment-methods-first-install-and-routine-updates).

---

## Historical development sketches (reference only; do not execute)

The following local and systemd snippets are retained as historical context, not
as current install/start procedures or additional services to run beside the
supported Compose profiles. In particular, the unqualified `docker compose up`
example below selects the root legacy web stack, while its illustrative `app`
service is not present in the checked-in Python Compose files. Use the command
selector above; inventory existing owners before any cutover.

## Option A: Docker Compose — illustrative deployment sketch

### 1. Project Structure

```
social-media-ai/
├── docker/
│   ├── docker-compose.yml     # Checked-in db/api sketch, not a production profile
│   └── Dockerfile
├── .env                      # Secrets (never committed)
├── requirements.txt
├── alembic.ini
├── migrations/
├── app/
├── cli/
└── ...
```

### 2. Illustrative Dockerfile

The snippet is not the checked-in Dockerfile and is not an incident command.

```dockerfile
FROM python:3.14-slim

WORKDIR /app

# System deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq-dev && \
    rm -rf /var/lib/apt/lists/*

# Python deps
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Project
COPY . .

# Non-root user
RUN useradd -m -s /bin/bash appuser
USER appuser

EXPOSE 8000

CMD ["python", "-m", "app.runtime"]
```

### 3. Illustrative runtime Compose

This historical `app` example is NOT the checked-in `db`/`api` Compose. Review a
production profile separately; the profile and its commands are not certified here.

```yaml
version: "3.9"

services:
  db:
    image: postgres:15-alpine
    environment:
      POSTGRES_DB: social_media
      POSTGRES_USER: ${POSTGRES_USER}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ${POSTGRES_USER}"]
      interval: 10s
      timeout: 5s
      retries: 5

  app:
    build: .
    ports:
      - "8000:8000"
    env_file: .env
    depends_on:
      db:
        condition: service_healthy
    volumes:
      - ./static:/app/app/static:ro
    restart: unless-stopped

volumes:
  pgdata:
```

### 4. .env

Copy from [CONFIGURATION.md](CONFIGURATION.md) and fill in values.

### 5. Deploy

```bash
# Build and start
docker compose up -d --build

# Run migrations
docker compose exec app python -m cli.main ...  # or run alembic inside container

# Check logs
docker compose logs -f app

# Health check
curl http://localhost:8000/readyz
```

---

## Option B: Systemd (Direct Install)

> **Historical sketch — reference only; do not execute.** This is not the current
> installation path. The supported server profiles are the isolated staging and
> production Compose files above; use the command selector at the top of this
> guide. The unit names, paths and `systemctl` commands below are illustrative and
> may not match any installed host. Running them on a live server restarts
> services and can interrupt in-flight work.

### 1. Install Dependencies

```bash
# Python
sudo apt update
sudo apt install -y python3.14 python3.14-venv python3.14-dev libpq-dev

# Create virtualenv
python3.14 -m venv /opt/smm-ai/venv
source /opt/smm-ai/venv/bin/activate

# Install project
cd /opt/smm-ai
git clone https://github.com/.../social-media-ai.git .
pip install -r requirements.txt

# Install telethon (optional, for L2 Telegram)
pip install -r requirements/telegram.txt
```

### 2. Configure

```bash
# Copy .env
sudo cp .env.example /opt/smm-ai/.env
sudo nano /opt/smm-ai/.env  # fill in values

# Set permissions
sudo chown -R smm-ai:smm-ai /opt/smm-ai
```

### 3. Systemd Service

Create `/etc/systemd/system/smm-ai.service`:

```ini
[Unit]
Description=ИИ Ассистент Runtime
After=network.target postgresql.service

[Service]
Type=simple
User=smm-ai
Group=smm-ai
WorkingDirectory=/opt/smm-ai
Environment="PATH=/opt/smm-ai/venv/bin"
EnvironmentFile=/opt/smm-ai/.env
ExecStart=/opt/smm-ai/venv/bin/python -m app.runtime
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable smm-ai
sudo systemctl start smm-ai
sudo systemctl status smm-ai
```

### 4. Worker Service (Optional)

Create `/etc/systemd/system/smm-ai-worker.service`:

```ini
[Unit]
Description=ИИ Ассистент Worker
After=network.target postgresql.service

[Service]
Type=simple
User=smm-ai
Group=smm-ai
WorkingDirectory=/opt/smm-ai
Environment="PATH=/opt/smm-ai/venv/bin"
EnvironmentFile=/opt/smm-ai/.env
ExecStart=/opt/smm-ai/venv/bin/python -m app.worker
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

---

## Nginx Reverse Proxy (Optional)

Create `/etc/nginx/sites-available/smm-ai`:

```nginx
server {
    listen 80;
    server_name smm.example.com;

    # Redirect to HTTPS
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name smm.example.com;

    ssl_certificate /etc/letsencrypt/live/smm.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/smm.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;
        proxy_connect_timeout 75s;
        send_timeout 300s;
    }

    location /static/ {
        alias /opt/smm-ai/app/static/;
        expires 30d;
    }
}
```

Enable:
```bash
sudo ln -s /etc/nginx/sites-available/smm-ai /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

---

## Database Migration

For an existing installation at `0190`, follow the [verified upgrade procedure](#upgrade-an-existing-database-from-0190-to-0191) before running any generic commands.

**⚠️ Single Migrator Rule:** Never run `alembic upgrade` in parallel from multiple processes/containers. If you have multiple app instances (e.g., in Docker Compose with `scale`), only **one** should run migrations. The others must wait for it to complete.

```bash
# Run Alembic migrations (single process only!)
python -m alembic upgrade head

# Or via CLI
python -m cli.main ...  # after bootstrap

# Verify
alembic current
alembic check
```

**Multiple migration heads / unexpected revision: stop and escalate.**
Do not choose a revision by its number or mark an unexecuted revision as applied.
The existing database must match the migration graph selected for the deployed
image. If the revision is unexpected, multiple, or inconsistent, do not switch
profiles or rerun first-install commands as recovery. The P7-T10 existing-dev
procedure is separate from the opt-in Initial profile and is not performed by
a normal deploy, owner bootstrap, or generic Alembic stamp.

### Upgrade an existing database from 0190 to 0191

Use a trusted, pinned checkout of the release with historical Alembic head
`0191` for the P7-T11 command below. Newer historical releases need a separate
normal forward upgrade after the verified 0191 step; this 0191 tool intentionally
refuses a newer target.
This prepares an already contracted T101 installation at `0190` by running
the reviewed label migration. `0191` is a no-op. The separate clean-install
profile `baseline_0191` is a different graph. Do not run Initial or stamp the
working database. Older, mixed and unsupported installations need a separate
upgrade plan.

#### On the database host

Run as a non-root user from the project root on macOS or Linux. Use the release Python 3.14 virtual environment with requirements.txt installed. Use the project's
Python environment and configuration, including the original keys. Set
`DB_SCHEMA=public` and a direct loopback `POSTGRES_URL` with explicit username,
database and no query parameters. Check environment overrides first. Use a trusted
database administrator with full backup access including pg_control_system,
all schemas and sequences. PostgreSQL 15/16 UTF8 and matching PostgreSQL binaries
(initdb, pg_ctl, createdb, pg_dump, pg_restore) must be on PATH. Allow space for
a full archive and private cluster in /tmp. For a VPS, run inside the appropriate
maintenance environment on that server. This is not a Compose orchestrator.

```sh
. .venv/bin/activate
python -m scripts.ops.upgrade_existing
python -m scripts.ops.upgrade_existing --rehearse
```

The interactive launcher offers choices 2 and 3. For a direct rehearsal use the explicit flag. Use only the trusted release checkout, including its Python
dependencies. No npm publication or credentials in command arguments are needed.

```sh
npx --offline --yes ./scripts/ops/upgrade-cli --rehearse
```

Stop writers including workers, cron and API before applying. Verify the reported
host, database, schema and skipped label count. Run the printed `--apply TARGET`
command on the same host. For the npm launcher, replace TARGET with the exact
value printed by the successful rehearsal.

```sh
npx --offline --yes ./scripts/ops/upgrade-cli --apply TARGET
```

Each apply takes a fresh full database archive, verifies
its private socket-only restore, rehearses and compares all public table row
fingerprints and sequences, and checks schema dumps including owners and grants.
The script locks public tables and rechecks state before running the same Alembic
step in a transaction. Only the marker and reviewed search label prefixes may
change. Keep writers stopped until the post-commit check, login and access to
encrypted records have been verified. Providers and application processes are
never started by the script.

#### Recover an existing database

The archive path is printed during step 2. Protect the full database dump as
sensitive data. Store the original role definitions, encryption keys and server
configuration separately. A dump does not include cluster globals. Default
directory is `~/.social-manager/backups`; use `--backups` outside the checkout
to override it. Only use a completed archive from a successful restore rehearsal.
On interruption or connection failure check the revision again before retrying.
If the commit succeeded but verification failed, keep writers off. Validate
`shasum -a 256 -c database.sha256` from the backup directory. Restore
`pg_restore --exit-on-error -d EMPTY_RECOVERY_DB database.dump` to a separate
empty target with the original roles, verify saved data and credentials, then
switch the application connection deliberately. Never overwrite the original
or guess a downgrade for populated search sources.

### Existing local public schema after Q-14

**Historical reference only.** The Q-14 sequence below is not a recipe for
P7-T10 or for a current routine deployment.

The bridge applies the former 0118 forward delta (the empty `action_audit_events`
table, guards and catalog registrations), aligns the task-action FK deletion rule and
global messenger-chat uniqueness with the current models, and removes only the empty
retired `oauth_pending` table and unused `analyze_type` enum. It then replaces
the old revision marker with `baseline_0118` in the same transaction. The baseline
retains the other current public definitions, defaults and indexes. The target is local
`social_manager/public` database at exactly revision `0117`, that the new objects are
absent. Duplicate chats, nonempty retired records, unexpected dependencies or other
schema drift abort the entire transaction. Existing row fingerprints must be unchanged (registry rows may only be
appended). It checks row hashes without exposing row contents. The bridge disables Alembic's
ordinary stamp registration hook and adds only the
audit resource, its view/export permissions, and owner/admin grants; those catalog rows
may increase.

First validate the baseline and rehearse the bridge, retaining the actual reports:

```bash
DB_SCHEMA=test_schema DB_TEST_SCHEMA=test_schema \
  python -m scripts.migrations.q14_validate_baseline --reset-test-schema
DB_SCHEMA=test_schema DB_TEST_SCHEMA=test_schema \
  python -m scripts.migrations.q14_rehearse_bridge --reset-test-schema
# Restore the final initial-schema contract and its canonical reference rows.
DB_SCHEMA=test_schema DB_TEST_SCHEMA=test_schema \
  python -m scripts.migrations.q14_validate_baseline --reset-test-schema
DB_SCHEMA=test_schema DB_TEST_SCHEMA=test_schema \
  python -m scripts.migrations.q14_compare_schemas --before-bridge
```

These maintenance commands reset only the explicitly disposable local test schema.
Take and verify a restorable backup of `public`, stop other schema writers, and obtain
separate owner authorization for the public apply. Then run exactly one migrator:

```bash
DB_SCHEMA=public DB_TEST_SCHEMA=test_schema \
  python -m scripts.migrations.q14_public_bridge --apply-public-transition
```

The rehearsal captures the canonical baseline catalog, clones only the real public
DDL and revision marker into test_schema, seeds references and executes the same
bridge. It compares the result strictly against the captured baseline before commit.

The command refuses any other database, schema, or current revision. It is not a
general-purpose `stamp` recipe; do not substitute `alembic stamp` or run it during
read-only triage. If its preflight or postcondition fails, the transaction rolls back;
stop writers and investigate before retrying. Public migrations remain
separately authorized even after successful test-schema validation.

---

### Initial profile
The normal `alembic upgrade head` path remains the historical graph. The
separate `initial` profile starts a *new empty* PostgreSQL 16 UTF8 database
from the frozen `baseline_0191` revision. Later migrations in this profile
are forward-only within this lineage, not a conversion path for installations
on the historical graph. Do not run these fresh-install commands against an existing development,
staging, production, or shared test database.

For a disposable, freshly created database, stop application processes and
other database clients. Configure `POSTGRES_URL` for that named database,
`DB_SCHEMA=public`, and the normal application configuration for synthetic
owner setup. Confirm the target before running, from the repository root:

```bash
.venv/bin/alembic --name initial upgrade head
.venv/bin/alembic --name initial current
.venv/bin/python -m scripts.setup.first_install
```

`current` must report this release’s Initial head, `i_p22t160_note_threads`.
That forward revision adds task-note thread fields without altering the frozen
baseline. The initial revision installs a pinned
schema-only artifact, two fixed social platforms and thirteen fixed scenario
presets. Regular first-install setup still seeds the access catalogs and
prompts for the first owner. It does not start the scheduler or any provider.
Verify the API readiness separately with runtime disabled. Repeating the
initial-profile upgrade at its head is an Alembic no-op, not a repair or reset
for disabled, edited, or deleted catalog entries.

Keep using the explicitly selected `initial` profile for Alembic on this
disposable database; switching between graphs will not adopt a schema.
No marker-stamping or downgrade procedure is provided. The clean installer
refuses a nonempty or unsupported target. The surrounding offline deployment
procedure is still required; the preflight checks are not an exclusion lock
against other processes connecting later.


#### Access bootstrap contract

The `baseline_0191` revision is excluded from the shared post-migration model
registrar. Immediately after the initial-profile upgrade, only the marker,
two platform rows and thirteen scenario-template rows are populated. Access
catalogs, role grants and the first owner belong to `scripts.setup.first_install`.
A repeat initial-profile upgrade after bootstrap must preserve those records
and sequence values. An opt-in PostgreSQL test in
`tests/tooling/test_p7_t10_initial_postgres.py` checks this boundary against a
separately provisioned exclusive private fixture; it never resets a database.

## Account bootstrap

Account bootstrap is separate from schema migration and never happens through a
public HTTP request:

- **Fresh stage install:** `scripts/ops/deploy_vps.sh staging <digest>` runs it
  after the migration and before the API starts. See
  [First installation on an empty database](#first-installation-on-an-empty-database).
- **Local development:** run `.venv/bin/python -m scripts.setup.first_install`
  once on the fresh development database.
- **Existing install with an owner:** nothing to do. Routine redeploys leave
  accounts, roles and grants unchanged.
- **Lost owner / non-empty install without one:** use
  `python -m scripts.setup.bootstrap_owner --verify` and the reviewed promotion
  path in [ACCESS_MIGRATION](ACCESS_MIGRATION.md#bootstrapping-the-owner-without-the-migration-p9-t06).
  Do not re-run the first-install command against populated data.

After the platform roles exist, ordinary accounts self-register; the owner
promotes a trusted account to platform `admin` (or `operator`) from `/admin`.
There is exactly one `superuser`, and no API/console path can mint another.

---

## Backup Strategy

### PostgreSQL

```bash
# Daily backup script
#!/bin/bash
BACKUP_DIR="/backups/postgres"
DATE=$(date +%Y%m%d_%H%M%S)
mkdir -p "$BACKUP_DIR"

pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  | gzip > "$BACKUP_DIR/social_media_$DATE.sql.gz"

# Retention is a separately approved policy; preserve incident-related backups.
# Do not prune evidence or assume seven days is an adequate recovery window.
```

Crontab:
```
0 2 * * * /opt/smm-ai/scripts/backup.sh
```

### Database consistency and recovery evidence

Do not use a live PostgreSQL data-volume tar as a claimed consistent backup.
Choose an authorized logical backup or PostgreSQL-aware physical backup/snapshot
with an explicit consistency/WAL policy and independently verified restore.
Backup credentials and customer data are sensitive; do not attach dumps to issues.
Protect the encryption key separately so restored encrypted records remain usable.
Restore into an isolated approved target first, never over the working database
as a diagnostic step. Backup file presence is not restore acceptance.

---

## Observation and conservative recovery

### Scope and source contract

Prepared from dev `10212b5e6a9f7808c103a0265b1a0aa8741f0bf3` on 2026-10-09.
This section is a read-first incident procedure, not a recovery tool or authority
to restart, migrate, replay, send, delete or change permissions. Confirm operator
authority, tenant, environment and the actual deployed revision before inspecting
any records. Repository behavior may differ from a target not yet updated.

Source anchors:

- [Health routes](../../app/core/health.py) and [main registration/startup](../../app/main.py).
- [Runtime owners](../../app/runtime.py), [actual Compose](../../docker/docker-compose.yml).
- [Dispatcher](../../app/jobs/dispatcher.py), [job manager](../../app/models/managers/job_manager.py).
- [Digest job binding/finalization](../../app/services/digest/job_delivery.py),
  [part state contract](../../app/services/digest/checkpoints.py),
  [outcome summary](../../app/services/digest/delivery_outcomes.py).

The runbook changes none of those files. Identity/queue/budget implementation
remains in its separately allocated lane. Existing owner-run checks are not rerun
or relabeled as a new recovery drill.

### 1. Confirm target and observe existing processes

Record UTC incident time, deployment SHA, service/container ownership and last
known good point. Use the actual unit name and Compose project/config of the
running target; do not start a second listener/scheduler/worker to diagnose it.
An API-only installation cannot prove background work is healthy.

On an authorized host, these commands inspect existing state only:

```bash
# Example unit name from the systemd sketch; substitute the actual installed unit.
systemctl show smm-ai.service --property=Id,ActiveState,SubState,MainPID,ExecMainStatus
# Repository Compose sketch, only if this is the config/project actually deployed.
docker compose -f docker/docker-compose.yml ps
```

Do not use `docker compose config`, process environments, `.env` dumps or command
lines containing DSNs/tokens as a support attachment. Do not launch `app.runtime`,
`app.worker`, a CLI task run or the update/bootstrap flow as a "health check".
Runtime startup seeds default tasks and starts a worker even with scheduling off.
SCHEDULER_ENABLED controls the scheduler, not pending-job processing/listening.
Stopping future schedules does not drain existing jobs or cancel in-flight sends.

### 2. Interpret the HTTP probes correctly

For an already running HTTP service, replace the address with its authorized
local/trusted endpoint. Commands discard bodies and show status only; do not
include embedded credentials in the URL or bypass TLS verification.

```bash
curl --silent --show-error --connect-timeout 2 --max-time 5 --output /dev/null --write-out '%{http_code}\n' http://127.0.0.1:8000/livez
curl --silent --show-error --connect-timeout 2 --max-time 5 --output /dev/null --write-out '%{http_code}\n' http://127.0.0.1:8000/readyz
```

| Probe | Meaning | Not evidence of |
| --- | --- | --- |
| `/livez` = 200 | HTTP process responds; no dependency query in this handler | DB, migrations, scheduler, worker, listener, provider or complete startup recovery |
| `/readyz` = 200 | One global Permission ORM count succeeded | Tenant rights, queue progress, all tables/schema revisions, digest delivery or production acceptance |
| `/readyz` = 503 | That DB read failed or timed out; response is a generic failure, not root cause | Proof that PostgreSQL itself is down rather than credentials/schema/permissions/driver failure |
| `/health` | Same readiness handler and 200/503 semantics, at the root path | A distinct process-only probe; `/api/v1/health` is not the contract used here |
| `/runtimez` = 200 | Recent running heartbeat plus held local owner lock in configured shared directory | DB health, useful queue/scheduler/listener progress, cross-host uniqueness or production acceptance |
| `/runtimez` = 503 | Presence is unconfirmed: unconfigured, missing, unavailable, invalid, starting, stopped or stale | Permission to start/restart runtime, provision storage, change permissions or reset DB |
| Client error / 000 | Address, network, proxy, process or client timeout needs investigation | A confirmed DB failure or a replay-safe message |

The response includes no-store and a UTC timestamp; DB readiness returns
status/database, liveness status only. The handler uses a two-second cooperative
async timeout; this is not a hard deadline for middleware/startup/uncooperative
drivers. A timeout is not a reason to repeatedly restart the DB/API.

`/runtimez` is a separate optional runtime-presence observation. See
[configuration and topology requirements](CONFIGURATION.md#optional-same-host-runtime-observation).
It is read-only, does not create files or query the DB, and always returns
`Cache-Control: no-store`. A 200 requires a held exclusive owner lock and a
`running` heartbeat no older than 60 seconds. A future timestamp, malformed or
oversized record cannot be green. Released ownership overrides even a recent
running record after process death; an unresponsive loop retaining ownership
becomes stale after the freshness window. During shutdown a heartbeat may still
be recent while cleanup drains; it does not promise continued task availability.

The response exposes only component, observation state, UTC heartbeat/response
time, age, random runtime ID and scheduler-enabled flag where evidence is valid;
no PID, hostname, path, DSN, customer data or raw exception is returned. This root
probe is infrastructure metadata, not a tenant/operator data endpoint. Keep it on
the same trusted monitoring boundary as existing probes. File reads run off the
HTTP event loop; the local filesystem is trusted, not a hard-deadline remote
storage dependency. Clock rollback conservatively reports invalid evidence.

Example read-only command for an **already running authorized service**:

```bash
curl --silent --show-error --connect-timeout 2 --max-time 5 http://127.0.0.1:8000/runtimez
```

Do not equate presence with queue progress. Follow scoped Job/delivery evidence
below even when `/runtimez` is green. No runtime startup, DB migration or deployment
was performed to validate this source change.

### 3. Inspect scoped outcomes, not only a green process

Use existing authorized UI/operator access in the affected workspace. Inspect
jobs/tasks/delivery records; do not create bypass SQL or export all tenants.
If existing access cannot expose sufficient evidence, escalate to the maintainer
for a separately authorized, schema-qualified read-only investigation. Do not
seed/grant roles or bypass identity checks to make a diagnostic succeed.

Minimal private evidence: tenant/task/job IDs; Job status, run_at, attempts,
max_attempts, locked_at/started_at/finished_at; related task last status/time;
original digest reference/run/generation/window; per-part statuses and aggregate
counts. Missing or malformed metadata is unknown, not an empty/unsent ledger.
Use the exact deployed contract: no new "partial Job status" is invented here.
Missing/NULL cost is unknown, not zero or proof that the summary can be rebuilt
for free; keep any known incurred cost and its original attribution.

| Symptom / evidence | Safe interpretation and next step | Do not do |
| --- | --- | --- |
| livez 200, readyz 503 | API responds but DB-read gate fails. Compare recent deployment/config changes and existing authorized DB diagnostics; escalate cause. | Loop restarts, stop the working DB for a test, reset/stamp/seed |
| Both 200, overdue backlog | API probe is not worker/scheduler health. Identify actual process owners; distinguish due jobs from future run_at/backoff. | Start a duplicate worker/listener, manually claim jobs |
| Old running job / unchanged locked_at | Age alone does not prove the worker or external effect is dead. Capture IDs, timestamps, attempt and process evidence; escalate ownership/race investigation. | Set pending/clear locked_at, call reap_stale, delete/recreate job |
| job_retry_scheduled | Existing automatic backoff may explain pending/future run_at. Observe original job rather than add another run. | Reduce run_at or force a second attempt while original may still run |
| job_returned_failure / terminal failure | Declared failure is not success; inspect bounded status/category under authorization and keep audit. | Treat absent notification as proof of success or replay authorization |
| job_completion_claim_lost / job_outcome_claim_lost | Old completion/failure write was refused by the checkpoint claim guard; ownership must be reconciled. | Repair result/status manually or assume generic queue fencing is solved |
| Collect run done with per-source errors/skips | Job completion need not mean every source succeeded. Preserve original partial/auth_required result and assess sources individually. | Reclassify partial results or overwrite the original audit |
| Summary build started without bound snapshot | `summary_build_requires_reconciliation`: cost/build may already have happened. Keep reservation and investigate. | Rebuild the summary, clear build_started or create another snapshot |
| Original request/window/run changed or missing | Original identity/reference cannot be trusted for resumption. Retain records and escalate. | Copy a payload reference, change period/window/generation or force_refresh |

Generic worker polling currently calls reap_stale (default 30 minutes) and
cleanup_done (default 24 hours) before claiming. Those are existing automatic
mutations, not commands in this runbook and not queue-wide leases/atomicity.
Do not invoke polling/drain as a read-only inspection. Original Job references
can be pruned; request owner-approved evidence preservation/controlled containment
when necessary. This documentation does not implement retention or pause controls.

### 4. Treat uncertain external delivery as possibly accepted

Distinguish Job pending/running/done/failed from the structured digest outcome
and each frozen target/part. Summaries count in_flight together with uncertain;
only all-confirmed parts yield `sent`. A failed Job does not prove no part sent.

| Frozen part / outcome | Meaning and safe handling |
| --- | --- |
| sent | Durable acknowledgement recorded. Never send it again as an incident test. |
| pending / rejected | Known-unsent candidates under the validated original ledger. Not operator replay permission: current binding, claim, request and generation still must validate. |
| in_flight / uncertain | The messenger MAY have accepted it, including cancellation/timeout or failed receipt commit. Preserve intent and existing IDs; inspect authorized recipient/provider evidence privately. No blind replay. |
| blocked | Stop for authorization/availability/operator review. Do not reactivate a revoked binding or retarget the frozen run. |
| partial | Some parts sent; inspect the complete ledger, not just the aggregate label. |
| unknown / NULL / malformed legacy state | Not proof of unsent content. Refuse inferred receipts; escalate. |

The publisher can automatically retry some known-unsent original pending jobs
according to its contract. This runbook offers **no manual resume/force command**.
Original job/run/window/generation/frozen recipients and content hashes must not
be replaced. If any acceptance is uncertain, keep the current evidence and get a
separate operator decision; no reset/new-generation/reconciliation UI is claimed.

`rate_limit_requires_operator_delay` / HTTP 429 stops automatic retry in this
publisher; verified Retry-After is not exposed by its current transport contract.
Do not guess a delay or hammer the provider. Ask the responsible operator to
reconcile provider scope and authorize a future change. Per-call pacing is not
a distributed limiter. Do not toggle DIGEST_CHECKPOINT_DELIVERY_ENABLED during
triage: rollback does not permit bound/reserved work to use the legacy sender.

### 5. Preserve safe evidence and escalate before changing state

Read only the necessary local log time window under operator authority. Logs,
Job.error, task.last_error, payloads, summaries, provider/ORM messages and screenshots
may contain secrets/customer data despite bounded dispatcher/handler warnings.
Do not paste raw logs, DSNs, `.env`, SQL parameters, report text, recipient addresses,
tokens or backups into an issue. Log grepping is not a reliable sanitization filter.

Share only a manually reviewed packet: incident/time/environment/revision;
process ownership; HTTP status; numeric tenant/task/job/run correlation and exact
static categories/counts; last known good point; suspected scope; steps already
taken; unresolved acceptance/ownership; requested owner decision. Keep necessary
private originals under the existing authorized retention policy, not as a new
public export. Absent delivery evidence is not negative delivery evidence.

Escalation/change gate:

1. Preserve audit/reservation/receipts; identify whether work is still in flight.
2. Ask the owner to authorize any drain/stop/restart/config/schema change and its
   exact scope. No automatic process intervention is performed by this guide.
3. For possible external acceptance, reconciliation comes before resumption.
   Any separately approved send must account for duplicate risk and recipients.
4. For DB/deployment problems, use a reviewed single-migrator/change plan and
   isolated restore validation. Never overwrite the working DB as a diagnostic.
5. Record decision, actor, exact version and resulting evidence before closing.
   Process recovery, job outcome, recipient delivery and release acceptance are
   separate; do not close on a green health probe alone.

### 6. Prepared tabletop review — not executed checks

Owner/operator can review these NEW documentation cases without invoking a live
fault or rerunning already completed application checks:

- [ ] DB-read 503 with livez 200 does not trigger restart/reset/stamp instructions.
- [ ] Healthy HTTP plus backlog checks process ownership, not a duplicate worker.
- [ ] Old running/claim-lost evidence produces escalation, not row repair/replay.
- [ ] Retry/backoff uses the original job; terminal/partial outcomes remain honest.
- [ ] in_flight/uncertain/NULL/legacy history never becomes a manual test send.
- [ ] Summary build uncertainty, changed scope/window and 429 stop for review.
- [ ] Shared incident packet is minimized/redacted; private receipts are preserved.
- [ ] Restart/migration/restore/activation remain separately approved changes.

No probe, service command, application test, DB, provider or messenger operation
was executed while authoring this runbook. It does not certify an environment or
supply a new recovery API. Review the Markdown and compare source contracts; live
staging/fault/restore exercises require their own approval and evidence.

---

## Update Procedure — separately authorized change, not incident triage

The following historical sketch assumes the existing and deployed migration
graphs match. It is not an automatic recovery action or a way to switch graphs.
Verify target/revision, migration plan, process ownership and in-flight deliveries; obtain
owner approval before executing installation/migration/restart commands. The
supported staging/production Compose profiles run migrations only through the
explicit deployment step; the older development Compose sketch still embeds a
startup migration and must not be used for production. Do not restart a generic
worker during ambiguous delivery merely because the HTTP process is unhealthy.

```bash
# 1. Pull latest code
cd /opt/smm-ai
git pull

# 2. Install deps
source venv/bin/activate
pip install -r requirements.txt

# 3. Run migrations
python -m alembic upgrade head

# 4. Restart service
sudo systemctl restart smm-ai
sudo systemctl restart smm-ai-worker  # if applicable

# 5. Verify
curl http://localhost:8000/readyz
journalctl -u smm-ai --since "5 minutes ago"
```

---

## Troubleshooting

Use [Observation and conservative recovery](#observation-and-conservative-recovery)
for incidents. Do not use direct credential-test sends, deprecated env digest
channel IDs, role/DB seeding or broad SQL dumps as diagnostic shortcuts. Recipient
authority is the active owned workspace channel binding, not an env destination
or operator chat. A separate approved deployment/credential change may use its
reviewed contract; no such action is included in this runbook.

---

## Release gates and first-host checklist

Repository preparation closes P7-T05/P7-T06 only. It does not waive the following
host-specific release gates or authorize production migrations, retention, sends,
or provider calls. Keep deployment-enable variables false until the host is ready.

| Gate | Required evidence / owner action |
| --- | --- |
| Host | Provision VPS; install Docker Engine, Compose v2 supporting `up --wait`, host Nginx and Python 3; verify RAM/disk, firewall (SSH/80/443), non-overlapping subnets and one runtime owner. |
| Secrets | Separate mode-600 staging/production env files; distinct keys/passwords; private offsite encryption-key custody; read-only GHCR pull login on VPS. Never rotate the production Fernet key during upgrade. |
| Ingress | Select DNS names, obtain certificates, replace host-vhost placeholders; run real `nginx -t`, verify HTTPS, secure cookies, `/app`, `/admin`, and rate-limit storage through the real proxy chain. Restrict staging to approved operator ingress (VPN/IP allowlist/auth). |
| GitHub | Create the `production` Environment with required reviewers and deployment branch restriction `master`; set SSH secrets and the fixed deployment directory variable. The `staging` Environment is unused while Actions run only on `master` ([Q-13](../audit/q/q-13-workflows.md)). |
| Schema | The [Q-14](../audit/q/q-14.md) initial baseline is complete and integrated. Before selecting the first production revision, validate that exact revision on the approved test schema and obtain separate apply approval. Set repository variable `PRODUCTION_MIGRATIONS_APPROVED_SHA` to that full commit only. A later commit requires fresh approval. |
| Recovery | Schedule protected logical backups with offsite copies and separately secured encryption keys; select RPO/RTO, retention and monitoring. Run an isolated verified restore before setting `PRODUCTION_BACKUP_READY=true`. Local pre-migration snapshots alone do not satisfy this gate. |
| Operations | Execute [P7-T02](../tasks/p7-t02.md) on staging: install, backup, restore, verify revision/schema, HTTP and controlled operation; record exact image digest and cleanup. |
| Delivery | Execute [P4-T01](../tasks/p4-t01.md) operator recovery without duplicate sends; use approved test recipients and preserve receipts. |
| Runtime / retention | Review and approve [P6-T01](../tasks/p6-t01.md) cutoff, backup and rollout before explicitly enabling `--profile runtime`; confirm no other systemd/container runtime owner exists. |
| Billing | Complete [P2-T09](../tasks/p2-t09.md) production billing verification before billable public use. Provider permission and availability remain separate integration gates. |

The workflow passes the approved digest to `deploy_vps.sh`. For a separately
approved manual production rollout, set `PRODUCTION_MIGRATIONS_APPROVED_IMAGE`
to the same immutable digest supplied as the second argument; the script rejects
missing/mismatched approval before contacting Docker. `APP_IMAGE` may override
the stored successful digest for a reviewed operator command. Never use mutable
`latest` tags or run direct production Alembic as a diagnostic.

### Rollback and interrupted rollout

Record the previous image digest and database revision before a rollout. The
stored digest changes only after successful API readiness and any intended
runtime restart; after a failed migration it still identifies the last successful
release, not necessarily the currently running containers. Inspect both states.

For a backward-compatible schema, stop the active runtime/API and use the
wrappers with `APP_IMAGE=<previous-reviewed-digest>` to pull and replace HTTP and
proxy with `up -d --no-deps --force-recreate api nginx`; verify `/readyz` and the
application before restarting the one previously active runtime. Record the
successful rollback digest explicitly. This API rollback does not downgrade the
schema. Do not invoke `deploy_vps.sh` with an older image as a schema rollback.
For an incompatible or partially applied migration, keep writers stopped and use
an approved restore/recovery plan against an isolated target first. No automatic
Alembic downgrade or destructive production restore is provided. A failed health
probe does not authorize replay, pruning or another provider call.

No VPS, real TLS certificate, live database restore, production rollout, or
external-provider smoke test was available during repository preparation. Hosted
CI configuration parsing and image building do not certify a running environment.
Those checks remain explicitly unrun and their task rows remain open.
