"""One-command self-host installation for a fresh VPS.

The deployment runbook in ``docs/platform/DEPLOYMENT.md`` is authoritative. This
command only sequences the documented steps for a person who receives the
repository link: generate a private env file, resolve the published image to an
immutable digest, migrate, create the first platform owner and verify readiness.

The owner password is never accepted here: ``scripts.setup.first_install`` reads
it from a TTY inside the API container. Nothing in this module imports the
application, so it runs before dependencies are installed.
"""

from __future__ import annotations

import argparse
import base64
import ipaddress
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
GHCR_REPO = "ghcr.io/starck43/social-media-ai"
DIGEST_RE = re.compile(r"^ghcr\.io/starck43/social-media-ai@sha256:[0-9a-f]{64}$")
TAG_RE = re.compile(r"^ghcr\.io/starck43/social-media-ai:([A-Za-z0-9_][A-Za-z0-9_.-]{0,127})$")

PROFILES = {
    "production": {
        "env_file": ".env.production",
        "deployed_file": ".deployed-image.production",
        "compose": "scripts/ops/production_compose.sh",
        "postgres_user": "social_ai",
        "postgres_db": "social_ai",
        "preferred_subnet": "172.30.42.0/24",
        "scheduler": "true",
        "health_port": 8226,
    },
    "staging": {
        "env_file": ".env.staging",
        "deployed_file": ".deployed-image.staging",
        "compose": "scripts/ops/staging_compose.sh",
        "postgres_user": "staging",
        "postgres_db": "social_ai_staging",
        "preferred_subnet": "172.30.43.0/24",
        "scheduler": "false",
        "health_port": 18000,
    },
}

STAGING_ENV_KEYS = (
    "ENVIRONMENT",
    "DEBUG",
    "SECRET_KEY",
    "PUBLIC_BASE_URL",
    "CREDENTIALS_KEY",
    "BACKEND_CORS_ORIGINS",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "POSTGRES_URL",
    "DB_SCHEMA",
    "DB_POOL",
    "REDIS_URL",
    "DOCKER_SUBNET",
    "NGINX_CONTAINER_IP",
    "SCHEDULER_ENABLED",
    "DATA_RETENTION_MONTHS",
)


class InstallError(RuntimeError):
    """The installer cannot continue safely; the message says why."""


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="selfhost_install.py",
        description=(
            "Install the product on a fresh VPS from a cloned repository. "
            "The first owner password is requested interactively, never as an argument."
        ),
        epilog="Run `--dry-run` first: it prints the plan and writes nothing.",
    )
    parser.add_argument(
        "--target",
        choices=sorted(PROFILES),
        default="production",
        help="production (default, scheduler enabled) or staging (validation only).",
    )
    parser.add_argument(
        "--image",
        help=(
            "Image to install: ghcr.io/starck43/social-media-ai@sha256:<64hex> or "
            "ghcr.io/starck43/social-media-ai:sha-<commit>. Default: the checked-out HEAD."
        ),
    )
    parser.add_argument(
        "--public-url",
        help="Public base URL, for example https://app.example.com (required for staging).",
    )
    parser.add_argument(
        "--subnet",
        help="Docker subnet to use, for example 172.30.42.0/24. Default: first free documented range.",
    )
    parser.add_argument(
        "--runtime",
        action="store_true",
        help="After a production install, start app.runtime so scheduled work runs.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Continue an interrupted install that already wrote its env file.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the plan, the resolved reference and the checks; change nothing.",
    )
    return parser.parse_args(argv)


def normalize_image_ref(raw: str) -> str:
    """Return a full GHCR reference; reject any other registry or repository."""
    value = raw.strip()
    if not value:
        raise InstallError("Empty image reference.")
    if value.startswith("sha-"):
        value = f"{GHCR_REPO}:{value}"
    if DIGEST_RE.match(value):
        return value
    if TAG_RE.match(value):
        return value
    raise InstallError(
        "Image must be ghcr.io/starck43/social-media-ai@sha256:<64hex> "
        "or ghcr.io/starck43/social-media-ai:sha-<commit>."
    )


def head_image_ref(root: Path = ROOT) -> str:
    """Return the published commit tag of the checked-out revision."""
    try:
        commit = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise InstallError("Cannot read the checked-out commit; pass --image explicitly.") from exc
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise InstallError("Unexpected git HEAD output; pass --image explicitly.")
    return f"{GHCR_REPO}:sha-{commit}"


def parse_digest(reference: str, output: str) -> str:
    """Turn `docker inspect` RepoDigests output into the immutable reference."""
    for candidate in output.split():
        candidate = candidate.strip()
        if DIGEST_RE.match(candidate):
            return candidate
    raise InstallError(f"Docker did not report an immutable digest for {reference}.")


def proxy_ip(subnet: ipaddress.IPv4Network) -> ipaddress.IPv4Address:
    """The container proxy address is the second usable address in the subnet."""
    address = subnet.network_address + 2
    if address not in subnet or address in {subnet.network_address, subnet.broadcast_address}:
        raise InstallError(f"Subnet {subnet} is too small for the proxy address.")
    return address


def _overlaps(candidate: ipaddress.IPv4Network, used: set[ipaddress.IPv4Network]) -> bool:
    return any(candidate.overlaps(existing) for existing in used)


def pick_subnet(used: set[ipaddress.IPv4Network], preferred: str, explicit: bool) -> ipaddress.IPv4Network:
    """Use the documented range unless it overlaps a host network, then scan the /16."""
    try:
        candidate = ipaddress.ip_network(preferred, strict=True)
    except ValueError as exc:
        raise InstallError(f"Invalid Docker subnet: {preferred}") from exc
    if not _overlaps(candidate, used):
        return candidate
    if explicit:
        raise InstallError(f"Docker subnet {candidate} overlaps a network on this host; pass another --subnet.")
    for third in range(256):
        alternative = ipaddress.ip_network(f"172.30.{third}.0/24")
        if not _overlaps(alternative, used):
            return alternative
    raise InstallError("No free /24 subnet left in 172.30.0.0/16; pass --subnet explicitly.")


def render_env(target: str, values: dict[str, str]) -> str:
    """Render the env file in the documented key order."""
    profile = PROFILES[target]
    ordered = [
        "ENVIRONMENT",
        "DEBUG",
        "SECRET_KEY",
        "PUBLIC_BASE_URL",
        "CREDENTIALS_KEY",
        "BACKEND_CORS_ORIGINS",
        "ADMIN_ENABLED",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
        "POSTGRES_URL",
        "DB_SCHEMA",
        "DB_POOL",
        "REDIS_URL",
        "DOCKER_SUBNET",
        "NGINX_CONTAINER_IP",
        "SCHEDULER_ENABLED",
        "SCHEDULER_POLL_SECONDS",
        "DATA_RETENTION_MONTHS",
        "LOG_LEVEL",
    ]
    if target == "staging":
        ordered = list(STAGING_ENV_KEYS)
    lines = [
        f"# Generated by scripts/ops/selfhost_install.py for {target}.",
        "# Keep this file private (mode 600) and never commit or copy it to another install.",
        f"# {profile['deployed_file']} records the image this installation runs.",
        "",
    ]
    for key in ordered:
        if key in values:
            lines.append(f"{key}={values[key]}")
    return "\n".join(lines) + "\n"


def env_values(
    target: str,
    *,
    password: str,
    secret_key: str,
    credentials_key: str,
    public_url: str,
    subnet: ipaddress.IPv4Network,
) -> dict[str, str]:
    profile = PROFILES[target]
    proxy = proxy_ip(subnet)
    values = {
        "ENVIRONMENT": "production",
        "DEBUG": "false",
        "SECRET_KEY": secret_key,
        "PUBLIC_BASE_URL": public_url,
        "CREDENTIALS_KEY": credentials_key,
        "BACKEND_CORS_ORIGINS": "[]",
        "ADMIN_ENABLED": "true",
        "POSTGRES_USER": profile["postgres_user"],
        "POSTGRES_PASSWORD": password,
        "POSTGRES_DB": profile["postgres_db"],
        "POSTGRES_URL": (
            f"postgresql+asyncpg://{profile['postgres_user']}:{password}" f"@db:5432/{profile['postgres_db']}"
        ),
        "DB_SCHEMA": "public",
        "DB_POOL": "pool",
        "REDIS_URL": "redis://redis:6379/0",
        "DOCKER_SUBNET": str(subnet),
        "NGINX_CONTAINER_IP": str(proxy),
        "SCHEDULER_ENABLED": profile["scheduler"],
        "SCHEDULER_POLL_SECONDS": "30",
        "DATA_RETENTION_MONTHS": "1",
        "LOG_LEVEL": "INFO",
    }
    if target == "staging":
        # The isolated staging profile accepts exactly these keys.
        values = {key: values[key] for key in STAGING_ENV_KEYS}
    return values


def validate_public_url(raw: str, target: str) -> str:
    value = raw.strip()
    if not value:
        if target == "staging":
            raise InstallError("Staging requires --public-url, for example https://stage.example.com.")
        return ""
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise InstallError("--public-url must be an absolute http(s) URL.")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise InstallError("--public-url must not contain a path, query or fragment.")
    return value.rstrip("/")


def validate_fernet_key(value: str) -> str:
    try:
        decoded = base64.urlsafe_b64decode(value.encode("ascii"))
    except (ValueError, UnicodeError) as exc:
        raise InstallError("Provided CREDENTIALS_KEY is not a valid Fernet key.") from exc
    if len(decoded) != 32 or base64.urlsafe_b64encode(decoded).decode("ascii") != value:
        raise InstallError("Provided CREDENTIALS_KEY is not a valid Fernet key.")
    return value


def docker(*args: str, capture: bool = False) -> str:
    command = ["docker", *args]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = ""
        stderr = getattr(exc, "stderr", "") or ""
        lines = stderr.strip().splitlines()
        if lines:
            detail = f" ({lines[-1]})"
        raise InstallError(f"Command failed: {' '.join(command)}{detail}") from exc
    if capture:
        return result.stdout
    return ""


def resolve_image(explicit: str | None, *, dry_run: bool) -> str:
    reference = normalize_image_ref(explicit) if explicit else head_image_ref()
    if dry_run:
        return reference
    try:
        docker("pull", reference)
    except InstallError as exc:
        hint = (
            "If this commit was never published, pass --image with a published "
            "ghcr.io/starck43/social-media-ai@sha256:<64hex> digest."
        )
        raise InstallError(f"Cannot pull {reference}. {hint} Details: {exc}") from exc
    if DIGEST_RE.match(reference):
        return reference
    reported = docker("inspect", "--format", "{{index .RepoDigests 0}}", reference, capture=True)
    return parse_digest(reference, reported)


def existing_install(target: str, resume: bool) -> None:
    profile = PROFILES[target]
    env_path = ROOT / profile["env_file"]
    deployed = ROOT / profile["deployed_file"]
    if resume:
        if not env_path.is_file():
            raise InstallError(f"--resume needs {profile['env_file']} from the interrupted install.")
        mode = env_path.stat().st_mode & 0o777
        if mode & 0o077:
            raise InstallError(f"{profile['env_file']} must be private (chmod 600).")
        if deployed.exists():
            # A completed install must not be re-run through the fresh-install path:
            # deploy_vps.sh performs the backup/migration/recreate under the
            # documented operator approval, not under this installer.
            raise InstallError(
                f"{profile['deployed_file']} exists; this install already completed. "
                "Use scripts/ops/deploy_vps.sh for upgrades instead of --resume."
            )
        return
    if env_path.exists():
        raise InstallError(
            f"{profile['env_file']} already exists; this is not a fresh install. "
            "Use scripts/ops/deploy_vps.sh for upgrades or --resume for an interrupted install."
        )
    if deployed.exists():
        raise InstallError(f"{profile['deployed_file']} already exists; this host already runs this target.")


def check_repository_files(target: str) -> None:
    required = [
        ROOT / PROFILES[target]["compose"],
        ROOT / "scripts/ops/deploy_vps.sh",
        (
            ROOT / "docker/docker-compose.production.yml"
            if target == "production"
            else ROOT / "docker/docker-compose.staging.yml"
        ),
    ]
    missing = [str(path.relative_to(ROOT)) for path in required if not path.is_file()]
    if missing:
        raise InstallError(f"Repository layout is incomplete; missing: {', '.join(missing)}.")


def interactive_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def check_runtime_dependencies() -> None:
    if not shutil.which("docker"):
        raise InstallError("Docker is required; install Docker Engine and Compose v2 first.")
    if not shutil.which("python3"):
        raise InstallError("python3 is required to generate the configuration.")
    try:
        subprocess.run(["docker", "compose", "version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise InstallError("Docker Compose v2 is required (`docker compose`, not `docker-compose`).") from exc
    if not interactive_terminal():
        raise InstallError(
            "This is an interactive installation: the first owner password is read from the terminal "
            "and is never accepted as an argument. Re-run from an interactive SSH session."
        )


def used_subnets() -> set[ipaddress.IPv4Network]:
    used: set[ipaddress.IPv4Network] = set()
    try:
        network_ids = docker("network", "ls", "-q", capture=True).split()
    except InstallError:
        return used
    for network_id in network_ids:
        try:
            output = docker(
                "network",
                "inspect",
                network_id,
                "--format",
                "{{range .IPAM.Config}}{{.Subnet}} {{end}}",
                capture=True,
            )
        except InstallError:
            continue
        for token in output.split():
            try:
                used.add(ipaddress.ip_network(token, strict=False))
            except ValueError:
                continue
    return used


def generate_credentials_key(image: str) -> str:
    code = "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    try:
        output = docker("run", "--rm", "--entrypoint", "python", image, "-c", code, capture=True)
    except InstallError as exc:
        raise InstallError("Could not generate CREDENTIALS_KEY inside the application image.") from exc
    return validate_fernet_key(output.strip())


def write_env(target: str, text: str) -> Path:
    profile = PROFILES[target]
    path = ROOT / profile["env_file"]
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise InstallError(f"{profile['env_file']} appeared during the install; refusing to overwrite.") from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    path.chmod(0o600)
    return path


def compose_command(target: str, *args: str) -> list[str]:
    return ["bash", str(ROOT / PROFILES[target]["compose"]), *args]


def step_commands(target: str, image: str) -> list[tuple[str, list[str], dict[str, str]]]:
    environment = {**os.environ, "APP_IMAGE": image}
    steps: list[tuple[str, list[str], dict[str, str]]] = []
    if target == "production":
        steps.extend(
            [
                (
                    "Start PostgreSQL and Redis",
                    compose_command(target, "up", "-d", "--wait", "db", "redis"),
                    environment,
                ),
                (
                    "Apply one reviewed migration",
                    compose_command(target, "run", "--rm", "--no-deps", "api", "alembic", "upgrade", "head"),
                    environment,
                ),
                (
                    "Create the first platform owner",
                    compose_command(
                        target, "run", "--rm", "--no-deps", "-it", "api", "python", "-m", "scripts.setup.first_install"
                    ),
                    environment,
                ),
                (
                    "Deploy API and proxy and verify readiness",
                    ["bash", str(ROOT / "scripts/ops/deploy_vps.sh"), "production", image],
                    {**environment, "PRODUCTION_MIGRATIONS_APPROVED_IMAGE": image},
                ),
            ]
        )
    else:
        steps.append(
            (
                "Deploy staging (pull, migrate, owner prompt, readiness)",
                ["bash", str(ROOT / "scripts/ops/deploy_vps.sh"), "staging", image],
                environment,
            )
        )
    return steps


def run_steps(target: str, image: str) -> None:
    for title, command, environment in step_commands(target, image):
        print(f"\n==> {title}")
        print(f"    {' '.join(command)}")
        try:
            result = subprocess.run(command, env=environment, check=False)
        except OSError as exc:
            raise InstallError(f"Could not start the step {title!r}: {exc}") from exc
        if result.returncode != 0:
            profile = PROFILES[target]
            raise InstallError(
                f"Stopped at: {title}. The env file {profile['env_file']} is kept; fix the cause "
                "and continue with --resume."
            )


def print_plan(target: str, image: str, *, resume: bool, runtime: bool, public_url: str) -> None:
    profile = PROFILES[target]
    print("Self-host installation plan")
    print(f"  target:        {target}")
    print(f"  repository:    {ROOT}")
    print(f"  image:         {image if DIGEST_RE.match(image) else image + ' (digest resolved on install)'}")
    print(f"  env file:      {profile['env_file']} (mode 600, generated)")
    print(f"  public URL:    {public_url or '(from the existing env file)' if resume else public_url or '(not set)'}")
    print(f"  scheduler:     {profile['scheduler']}")
    print(f"  health check:  http://127.0.0.1:{profile['health_port']}/readyz")
    if not resume:
        print("  credentials:   SECRET_KEY, CREDENTIALS_KEY and POSTGRES_PASSWORD are generated")
    print("  owner:         prompted interactively by scripts.setup.first_install")
    if runtime:
        print("  runtime:       app.runtime will be started after the deploy")
    print("\nSteps:")
    for index, (title, command, _environment) in enumerate(step_commands(target, image), start=1):
        print(f"  {index}. {title}")
        print(f"     {' '.join(command)}")
    if runtime:
        print(f"  {len(step_commands(target, image)) + 1}. Start app.runtime")
        print("     " + " ".join(compose_command(target, "--profile", "runtime", "up", "-d", "--no-deps", "runtime")))


def start_runtime(target: str, image: str) -> None:
    print("\n==> Start app.runtime (scheduled work, digests, listeners)")
    command = compose_command(target, "--profile", "runtime", "up", "-d", "--no-deps", "runtime")
    print(f"    {' '.join(command)}")
    try:
        result = subprocess.run(command, env={**os.environ, "APP_IMAGE": image}, check=False)
    except OSError as exc:
        raise InstallError(f"Could not start app.runtime: {exc}") from exc
    if result.returncode != 0:
        raise InstallError(
            "The API is installed, but app.runtime did not start. Start it later with the command above."
        )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    target = args.target
    profile = PROFILES[target]
    try:
        check_repository_files(target)
        existing_install(target, args.resume)
        if args.runtime and target != "production":
            raise InstallError("--runtime applies to the production target only; staging is API-only.")
        public_url = "" if args.resume else validate_public_url(args.public_url or "", target)
        if not args.dry_run:
            check_runtime_dependencies()
        image = resolve_image(args.image, dry_run=args.dry_run)
        if args.dry_run:
            print_plan(target, image, resume=args.resume, runtime=args.runtime, public_url=public_url)
            return 0
        if args.resume:
            print(f"Resuming with the existing {profile['env_file']}.")
        else:
            subnet = pick_subnet(used_subnets(), args.subnet or profile["preferred_subnet"], bool(args.subnet))
            secret_key = secrets.token_urlsafe(64)
            password = secrets.token_hex(32)
            credentials_key = generate_credentials_key(image)
            values = env_values(
                target,
                password=password,
                secret_key=secret_key,
                credentials_key=credentials_key,
                public_url=public_url,
                subnet=subnet,
            )
            path = write_env(target, render_env(target, values))
            print(f"Wrote {path} with mode 600 (secrets were generated, not printed).")
        run_steps(target, image)
        if args.runtime:
            start_runtime(target, image)
    except InstallError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted. The env file is kept; continue with --resume.", file=sys.stderr)
        return 130
    print(
        "\nInstalled. API listens on loopback "
        f"http://127.0.0.1:{profile['health_port']} — put Nginx/TLS in front of it "
        "(see nginx/vps-sites.conf.example), then sign in at /login."
    )
    print("Register additional people at /register and promote trusted ones to platform admin at /admin.")
    if target == "production" and not args.runtime:
        print(
            "Scheduled work is off until app.runtime starts: "
            + " ".join(compose_command(target, "--profile", "runtime", "up", "-d", "--no-deps", "runtime"))
        )
    print("Do not regenerate the env file: CREDENTIALS_KEY protects stored provider tokens.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
