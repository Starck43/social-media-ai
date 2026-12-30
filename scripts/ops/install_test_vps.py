"""Install a new, dedicated test-VPS stack. Never deploy over an existing stack."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
from base64 import urlsafe_b64encode
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PROBE = """
BEGIN READ ONLY;
SELECT pg_catalog.json_build_object(
  'system', (SELECT system_identifier::text FROM pg_catalog.pg_control_system()),
  'db', pg_catalog.current_database(),
  'major', pg_catalog.current_setting('server_version_num')::integer / 10000,
  'marker', pg_catalog.to_regclass('public.alembic_version') IS NOT NULL,
  'tables', (SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
             ON n.oid=c.relnamespace WHERE n.nspname='public'));
COMMIT;
"""
OWNER_PROBE = """
BEGIN READ ONLY;
SELECT pg_catalog.json_build_object('revisions',
   (SELECT pg_catalog.json_agg(version_num) FROM public.alembic_version),
   'accounts', (SELECT count(*) FROM public.users),
   'owners', (SELECT count(*) FROM public.users u JOIN public.roles r
              ON r.id=u.role_id WHERE r.codename='superuser' AND u.is_active));
COMMIT;
"""
INITIAL = ("alembic", "--name", "initial", "upgrade", "head")
HEALTH_WAIT_SECONDS = 120
COMPOSE_PROCESS_TIMEOUT_SECONDS = 135
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")
PROJECT = re.compile(r"social-ai-test-[a-f0-9]{16}")
HEAD = re.compile(r"[a-f0-9]{40}")


class Refusal(RuntimeError):
    """An invariant did not hold; do not try an automatic repair."""


def parsed(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-url", required=True, help="HTTPS origin for an independently approved edge.")
    parser.add_argument("--port", type=int, default=18080, help="Private loopback HTTP port.")
    parser.add_argument("--state-dir", type=Path, default=Path.home() / ".local/state/social-media-ai/test-vps")
    parser.add_argument("--rootless", action="store_true", help="Use this user’s local rootless Docker socket.")
    parser.add_argument("--rootless-socket", type=Path, help="Override with an owner-only local rootless socket.")
    parser.add_argument("--build-ca", type=Path, help="Trusted, build-only PEM bundle outside the checkout.")
    parser.add_argument("--resume", action="store_true", help="Continue only the exact previously recorded install.")
    parser.add_argument(
        "--dry-run", action="store_true", help="Read prerequisites only, never write or start services."
    )
    args = parser.parse_args(argv)
    try:
        url = urlsplit(args.public_url)
        valid = (
            url.scheme == "https"
            and url.hostname
            and re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", url.hostname)
            and url.netloc.lower() in (url.hostname, url.hostname + ":443")
            and url.username is None
            and url.password is None
            and url.port in (None, 443)
            and url.path in ("", "/")
            and not url.query
            and not url.fragment
            and 1024 <= args.port <= 65535
        )
    except ValueError:
        valid = False
    if not valid:
        parser.error("Use a HTTPS origin without credentials or a path, and a loopback port in 1024..65535.")
    if args.rootless_socket is not None and (not args.rootless or not args.rootless_socket.is_absolute()):
        parser.error("--rootless-socket requires --rootless and an absolute private socket path.")
    if args.resume and args.build_ca is not None:
        parser.error("--resume uses the recorded image and does not take --build-ca.")
    args.public_url = args.public_url.rstrip("/")
    return args


def trusted_build_ca(candidate):
    """Validate a local operator-supplied certificate bundle without displaying it."""
    if candidate is None:
        return None
    path = candidate.resolve(strict=True)
    if (
        not path.is_file()
        or path.is_relative_to(ROOT)
        or any(char in str(path) for char in ",\r\n")
        or not 0 < path.stat().st_size <= 2 * 1024 * 1024
    ):
        raise Refusal("Supply a regular PEM certificate bundle outside the checkout.")
    remainder = re.sub(
        rb"-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----",
        b"",
        path.read_bytes(),
    )
    if remainder.strip():
        raise Refusal("The supplied PEM may contain certificates only.")
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cafile=str(path))
    except (OSError, ssl.SSLError) as exc:
        raise Refusal("The supplied trusted PEM certificate bundle is invalid.") from exc
    return path


class Commands:
    """No shell and no inherited Docker/Compose override variables."""

    def __init__(self, *, rootless, rootless_socket=None):
        self.rootless = rootless
        if rootless and os.getuid() == 0:
            raise Refusal("Run rootless Docker as its private owning user.")
        if rootless_socket is not None:
            private(rootless_socket.parent, directory=True)
        path = rootless_socket or Path(f"/run/user/{os.getuid()}/docker.sock" if rootless else "/var/run/docker.sock")
        mode = path.lstat()
        if not stat.S_ISSOCK(mode.st_mode) or mode.st_uid != (os.getuid() if rootless else 0):
            raise Refusal("Expected the local Unix socket owned by the selected Docker daemon.")
        self.endpoint = f"unix://{path}"
        self.env = {k: os.environ[k] for k in ("HOME", "PATH", "TERM") if k in os.environ}
        self.env["GIT_NO_REPLACE_OBJECTS"] = "1"

    def run(self, argv, *, quiet=True, fd=None, timeout=None):
        try:
            return subprocess.run(
                argv,
                check=True,
                cwd=ROOT,
                env=self.env,
                stdin=fd,
                stdout=subprocess.PIPE if quiet else None,
                stderr=subprocess.PIPE if quiet else None,
                text=True,
                timeout=timeout,
            ).stdout
        except subprocess.TimeoutExpired as exc:
            raise Refusal(
                "The bounded startup command timed out; inspect the private test stack before resuming."
            ) from exc
        except (OSError, subprocess.CalledProcessError) as exc:
            raise Refusal(f"Command failed: {argv[0]} {argv[1]} (details not printed).") from exc

    def docker(self, *args, **kw):
        return self.run(("docker", "--host", self.endpoint, *args), **kw)

    def head(self):
        head = self.run(("git", "rev-parse", "--verify", "HEAD^{commit}")).strip()
        if not HEAD.fullmatch(head):
            raise Refusal("Expected an exact Git commit.")
        entrypoint = self.run(("git", "show", f"{head}:alembic.ini"))
        if "[initial]" not in entrypoint:
            raise Refusal("This commit does not contain the opt-in Initial profile.")
        installer = self.run(("git", "show", f"{head}:scripts/ops/install_test_vps.py"))
        if installer.encode() != Path(__file__).read_bytes():
            raise Refusal("The installer must be the exact tracked version from this commit.")
        attributes = self.run(("git", "rev-parse", "--git-path", "info/attributes")).strip()
        if (ROOT / attributes).exists():
            raise Refusal("Local Git archive attributes are unsupported.")
        return head

    def build(self, commit, tag, build_ca, *, proxy=False):
        tree = f"{commit}:scripts/ops/test_vps_proxy" if proxy else commit
        dockerfile = "Dockerfile" if proxy else "docker/Dockerfile"
        with tempfile.TemporaryFile() as archive:
            try:
                subprocess.run(
                    ("git", "-c", "core.attributesFile=/dev/null", "archive", "--format=tar", tree),
                    cwd=ROOT,
                    env=self.env,
                    stdout=archive,
                    check=True,
                )
            except (OSError, subprocess.CalledProcessError) as exc:
                raise Refusal("Could not archive the exact committed source.") from exc
            archive.seek(0)
            ca = ("--secret", f"id=test_vps_build_ca,src={build_ca}") if build_ca and not proxy else ()
            self.docker(
                "buildx",
                "build",
                "--builder",
                "default",
                "--load",
                "--tag",
                tag,
                *ca,
                "--file",
                dockerfile,
                "-",
                quiet=False,
                fd=archive,
            )
        return self.image(tag)

    def image(self, tag):
        image = self.docker("image", "inspect", "--format", "{{.Id}}", tag).strip()
        if not IMAGE_ID.fullmatch(image):
            raise Refusal("Expected an immutable local API image ID.")
        return image

    def engine(self):
        v = self.docker("compose", "version", "--short").strip()
        match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?", v)
        if not match or (int(match[1]), int(match[2])) < (2, 20):
            raise Refusal("Docker Compose v2.20 or newer is required.")
        release = self.docker("version", "--format", "{{.Server.Version}}").strip()
        version = re.fullmatch(r"(\d+)\.\d+\.\d+(?:[-+].*)?", release)
        if not version or int(version[1]) < 28:
            raise Refusal("Docker Engine 28 or newer is required for loopback publication.")
        security = json.loads(self.docker("info", "--format", "{{json .SecurityOptions}}")) or []
        if any("name=rootless" in option for option in security) != self.rootless:
            raise Refusal("The Docker engine does not match the selected local rootless/rootful profile.")
        self.docker("buildx", "version")
        info = self.docker("info", "--format", "{{.ID}}").strip()
        if not re.fullmatch(r"[A-Za-z0-9:_-]{6,128}", info):
            raise Refusal("Could not verify a local Docker engine identity.")
        return info


def compose_spec(tag, proxy_tag, port, url):
    password = secrets.token_hex(32)
    credentials_key = urlsafe_b64encode(secrets.token_bytes(32)).decode()
    pii_encryption_key = urlsafe_b64encode(secrets.token_bytes(32)).decode()
    pii_index_key = urlsafe_b64encode(secrets.token_bytes(32)).decode()
    return {
        "services": {
            "db": {
                "image": "postgres:16-alpine",
                "environment": {
                    "POSTGRES_USER": "test_install",
                    "POSTGRES_DB": "test_install",
                    "POSTGRES_PASSWORD": password,
                },
                "volumes": ["pgdata:/var/lib/postgresql/data"],
                "healthcheck": {
                    "test": ["CMD", "pg_isready", "-U", "test_install", "-d", "postgres"],
                    "interval": "2s",
                    "timeout": "2s",
                    "retries": 30,
                },
            },
            "redis": {
                "image": "redis:7-alpine",
                "command": ["redis-server", "--save", "", "--appendonly", "no"],
                "healthcheck": {"test": ["CMD", "redis-cli", "ping"], "interval": "2s", "timeout": "2s", "retries": 30},
            },
            "api": {
                "image": tag,
                "pull_policy": "never",
                "command": ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"],
                "environment": {
                    "ENVIRONMENT": "production",
                    "DEBUG": "false",
                    "SECRET_KEY": secrets.token_urlsafe(64),
                    "CREDENTIALS_KEY": credentials_key,
                    "PII_ENCRYPTION_KEYS": pii_encryption_key,
                    "PII_INDEX_KEY": pii_index_key,
                    "PUBLIC_BASE_URL": url,
                    "BACKEND_CORS_ORIGINS": "[]",
                    "DB_SCHEMA": "public",
                    "POSTGRES_URL": f"postgresql+asyncpg://test_install:{password}@db:5432/test_install",
                    "REDIS_URL": "redis://redis:6379/0",
                    "SCHEDULER_ENABLED": "false",
                    "DATA_RETENTION_MONTHS": "1",
                },
                "healthcheck": {
                    "test": [
                        "CMD",
                        "python",
                        "-c",
                        "from http.client import HTTPConnection; c = HTTPConnection('127.0.0.1', 8000, timeout=3); "
                        "c.request('GET', '/readyz'); raise SystemExit(c.getresponse().status != 200)",
                    ],
                    "interval": "5s",
                    "timeout": "4s",
                    "retries": 24,
                },
            },
            "proxy": {
                "image": proxy_tag,
                "pull_policy": "never",
                "ports": [f"127.0.0.1:{port}:8080"],
                "networks": ["default", "edge"],
                "read_only": True,
                "tmpfs": ["/tmp"],
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "healthcheck": {
                    "test": [
                        "CMD",
                        "wget",
                        "-Y",
                        "off",
                        "-T",
                        "3",
                        "-q",
                        "-O",
                        "/dev/null",
                        "http://127.0.0.1:8080/readyz",
                    ],
                    "interval": "5s",
                    "timeout": "4s",
                    "retries": 24,
                },
            },
        },
        "networks": {
            "default": {"internal": True},
            "edge": {"driver": "bridge", "driver_opts": {"com.docker.network.bridge.host_binding_ipv4": "127.0.0.1"}},
        },
        "volumes": {"pgdata": {}},
    }


def private(path, *, directory=False):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Refusal(f"{path.name} must be private, local and owned by the installer.")


def put_json(path, obj):
    serialized = json.dumps(obj, sort_keys=True)
    fd, scratch = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as out:
            out.write(serialized)
            out.flush()
            os.fsync(out.fileno())
        os.replace(scratch, path)
        directory_fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(scratch).unlink(missing_ok=True)
    return hashlib.sha256(serialized.encode()).hexdigest()


class Install:
    def __init__(self, cli, cmd, commit, engine):
        self.cli, self.cmd, self.commit, self.engine = cli, cmd, commit, engine
        self.journal = cli.state_dir / "install.json"
        self.config = cli.state_dir / "compose.json"

    def compose(self, state, *args, **kw):
        if (
            not PROJECT.fullmatch(state["project"])
            or self.cmd.image(state["tag"]) != state["image"]
            or self.cmd.image(state["proxy_tag"]) != state["proxy_image"]
        ):
            raise Refusal("Dedicated project identity or local image changed.")
        return self.cmd.docker(
            "compose", "-p", state["project"], "--env-file", "/dev/null", "-f", str(self.config), *args, **kw
        )

    def probe(self, db, query):
        result = self.cmd.docker(
            "exec",
            db,
            "psql",
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "test_install",
            "-d",
            "test_install",
            "-c",
            query,
        )
        return json.loads(result)

    def target(self, state):
        project = state["project"]
        db = self.compose(state, "ps", "--no-trunc", "-q", "db").strip()
        redis = self.compose(state, "ps", "--no-trunc", "-q", "redis").strip()
        if not re.fullmatch(r"[0-9a-f]{64}", db) or not re.fullmatch(r"[0-9a-f]{64}", redis):
            raise Refusal("Expected exactly one running database and Redis in the dedicated project.")
        for identifier, service in ((db, "db"), (redis, "redis")):
            format_string = '{{index .Config.Labels "com.docker.compose.project"}} '
            format_string += '{{index .Config.Labels "com.docker.compose.service"}} {{.State.Health.Status}}'
            labels = self.cmd.docker("container", "inspect", "--format", format_string, identifier).strip()
            if labels != f"{project} {service} healthy":
                raise Refusal("Unexpected or unhealthy dedicated service.")
        volume = project + "_pgdata"
        mounts = json.loads(self.cmd.docker("container", "inspect", "--format", "{{json .Mounts}}", db))
        if not any(
            m.get("Type") == "volume" and m.get("Name") == volume and m.get("Destination") == "/var/lib/postgresql/data"
            for m in mounts
        ):
            raise Refusal("The expected dedicated PostgreSQL volume is not mounted.")
        metadata = self.probe(db, SCHEMA_PROBE)
        if metadata["db"] != "test_install" or metadata["major"] != 16 or not metadata["system"].isdigit():
            raise Refusal("Unexpected PostgreSQL database identity or major version.")
        pin = {"db": db, "redis": redis, "volume": volume, "system": metadata["system"]}
        if state.get("target") is not None and state["target"] != pin:
            raise Refusal("The recorded PostgreSQL or Redis target changed.")
        return pin, metadata

    def owner_state(self, pin):
        state = self.probe(pin["db"], OWNER_PROBE)
        # Query the pinned Git tree used to build this installation, never a mutable checkout.
        if __package__:
            from .preflight_db_upgrade import release_chain
        else:
            from preflight_db_upgrade import release_chain

        with tempfile.TemporaryDirectory() as folder:
            files = self.cmd.run(("git", "ls-tree", "--name-only", self.commit, "migrations/current/"))
            for name in files.splitlines():
                if name.endswith(".py"):
                    (Path(folder) / Path(name).name).write_text(self.cmd.run(("git", "show", f"{self.commit}:{name}")))
            head = release_chain(Path(folder))[-1]
        if state["revisions"] != [head]:
            raise Refusal("Only the exact release head is supported; there is no adoption.")
        if state["owners"] == 1:
            return "present"
        if state["accounts"] == 0 and state["owners"] == 0:
            return "empty"
        raise Refusal("The target has unexpected accounts or owner state.")

    def start(self):
        project = "social-ai-test-" + secrets.token_hex(8)
        tag = project + ":local"
        proxy_tag = project + ":proxy"
        for object_type in ("ps", "network", "volume"):
            subcmd = ("ps", "-aq") if object_type == "ps" else (object_type, "ls", "-q")
            if self.cmd.docker(*subcmd, "--filter", f"label=com.docker.compose.project={project}").strip():
                raise Refusal("A Docker object already uses this test project name.")
        if project + "_pgdata" in self.cmd.docker("volume", "ls", "--format", "{{.Name}}").splitlines():
            raise Refusal("The new project volume name is already in use.")
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", self.cli.port))
        except OSError as exc:
            raise Refusal("The dedicated loopback port is already in use.") from exc
        image = self.cmd.build(self.commit, tag, self.cli.build_ca)
        proxy_image = self.cmd.build(self.commit, proxy_tag, None, proxy=True)
        signature = put_json(self.config, compose_spec(tag, proxy_tag, self.cli.port, self.cli.public_url))
        state = {
            "version": 2,
            "engine": self.engine,
            "endpoint": self.cmd.endpoint,
            "project": project,
            "tag": tag,
            "image": image,
            "proxy_tag": proxy_tag,
            "proxy_image": proxy_image,
            "config": signature,
            "commit": self.commit,
            "url": self.cli.public_url,
            "port": self.cli.port,
            "target": None,
            "complete": False,
        }
        put_json(self.journal, state)
        self.compose(state, "config", "--quiet")
        self.start_services(state, "db", "redis")
        pin, metadata = self.target(state)
        if metadata["marker"] or metadata["tables"]:
            raise Refusal("The new PostgreSQL volume was not empty.")
        state["target"] = pin
        put_json(self.journal, state)
        return state

    def resume(self):
        private(self.config)
        private(self.journal)
        state = json.loads(self.journal.read_text())
        if (
            state["version"] != 2
            or state["engine"] != self.engine
            or state["endpoint"] != self.cmd.endpoint
            or state["commit"] != self.commit
            or state["tag"] != state["project"] + ":local"
            or state["proxy_tag"] != state["project"] + ":proxy"
            or state["url"] != self.cli.public_url
            or state["port"] != self.cli.port
            or state["complete"]
            or state["target"] is None
            or state["config"] != hashlib.sha256(self.config.read_bytes()).hexdigest()
        ):
            raise Refusal("Cannot resume: incomplete proof, changed inputs, or installation already completed.")
        return state

    def start_services(self, state, *services, isolated=False):
        options = ("--no-deps", "--no-recreate") if isolated else ()
        self.compose(
            state,
            "up",
            "-d",
            *options,
            "--wait",
            "--wait-timeout",
            str(HEALTH_WAIT_SECONDS),
            *services,
            timeout=COMPOSE_PROCESS_TIMEOUT_SECONDS,
        )

    def http_container(self, state, service):
        project = state["project"]
        identifier = self.compose(state, "ps", "--no-trunc", "-q", service).strip()
        if not re.fullmatch(r"[0-9a-f]{64}", identifier):
            raise Refusal("Expected exactly one running HTTP service container.")
        prefix = ("container", "inspect", "--format")
        identity_format = '{{index .Config.Labels "com.docker.compose.project"}} '
        identity_format += '{{index .Config.Labels "com.docker.compose.service"}} {{.Image}}'
        expected_image = state["image"] if service == "api" else state["proxy_image"]
        identity = self.cmd.docker(*prefix, identity_format, identifier).strip()
        networks = json.loads(self.cmd.docker(*prefix, "{{json .NetworkSettings.Networks}}", identifier))
        ports = json.loads(self.cmd.docker(*prefix, "{{json .NetworkSettings.Ports}}", identifier))
        active_ports = {name: binding for name, binding in ports.items() if binding}
        if service == "api":
            expected_networks = {project + "_default"}
            expected_ports = {}
        else:
            expected_networks = {project + "_default", project + "_edge"}
            expected_ports = {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(self.cli.port)}]}
        status_format = "{{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}"
        health = self.cmd.docker(*prefix, status_format, identifier).strip()
        if health != "healthy":
            raise Refusal(f"The {service} container did not become healthy within the startup bound.")
        if (
            identity != f"{project} {service} {expected_image}"
            or networks.keys() != expected_networks
            or active_ports != expected_ports
        ):
            raise Refusal("The HTTP service image, project, networks or effective port bindings do not match.")

    def apply(self, state):
        project = state["project"]
        if not PROJECT.fullmatch(project):
            raise Refusal("Unexpected dedicated project name.")
        active = self.cmd.docker(
            "ps",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            '{{.Label "com.docker.compose.oneoff"}}',
        )
        if any(value.strip().lower() == "true" for value in active.splitlines()):
            raise Refusal("A previous one-off install command is still running; refusing to race it.")
        pin, metadata = self.target(state)
        if not metadata["marker"]:
            if metadata["tables"]:
                raise Refusal("Non-empty database without an Initial marker; no installation attempted.")
            self.compose(state, "run", "--rm", "--no-deps", "-T", "api", *INITIAL, quiet=False)
            pin, metadata = self.target(state)
            if not metadata["marker"]:
                raise Refusal("Initial did not create its marker.")
        if self.owner_state(pin) == "empty":
            self.compose(
                state, "run", "--rm", "--no-deps", "api", "python", "-m", "scripts.setup.first_install", quiet=False
            )
            pin, _ = self.target(state)
            if self.owner_state(pin) != "present":
                raise Refusal("The first owner was not verified.")
        self.start_services(state, "api", isolated=True)
        self.http_container(state, "api")
        self.start_services(state, "proxy", isolated=True)
        self.http_container(state, "proxy")
        client = http.client.HTTPConnection("127.0.0.1", self.cli.port, timeout=5)
        try:
            client.request("GET", "/readyz")
            if client.getresponse().status != 200:
                raise Refusal("The local HTTP readiness check failed.")
        finally:
            client.close()
        state["complete"] = True
        put_json(self.journal, state)


def main(argv=None):
    args = parsed(argv)
    try:
        args.build_ca = trusted_build_ca(args.build_ca)
        cmd = Commands(rootless=args.rootless, rootless_socket=args.rootless_socket)
        commit, engine = cmd.head(), cmd.engine()
        if args.dry_run:
            print(f"Plan only: committed source {commit}; dedicated PostgreSQL 16; 127.0.0.1:{args.port}.")
            return 0
        if not sys.stdin.isatty():
            raise Refusal("Run from an interactive terminal for the first-owner prompt.")
        args.state_dir = args.state_dir.absolute()
        if args.resume and not args.state_dir.is_dir():
            raise Refusal("Resume requires existing private state.")
        args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        private(args.state_dir, directory=True)
        lock_fd = os.open(args.state_dir / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock_fd) as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Refusal("This dedicated installation is already in progress.") from exc
            install = Install(args, cmd, commit, engine)
            if not args.resume and (install.journal.exists() or install.config.exists()):
                raise Refusal("Existing state; use --resume only for the same interrupted installation.")
            install.apply(install.resume() if args.resume else install.start())
    except KeyboardInterrupt:
        print(
            "Test install interrupted. Use --resume only with the same checkout and recorded target.", file=sys.stderr
        )
        return 130
    except (Refusal, OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as exc:
        print(f"Test install stopped: {exc if isinstance(exc, Refusal) else type(exc).__name__}.", file=sys.stderr)
        return 2
    print(f"Local /readyz returned 200 on 127.0.0.1:{args.port}. Verify restricted HTTPS and login separately.")
    print(f"Private install state: {args.state_dir}. Preserve it; never copy the credentials between environments.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
