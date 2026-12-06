"""Focused tests for the P22-T46 one-command self-host installer.

Everything here reads source or runs the installer with --dry-run; no Docker,
network or database is touched.
"""

from __future__ import annotations

import base64
import ipaddress
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ops import selfhost_install as installer

ROOT = Path(__file__).resolve().parents[2]
__source_only__ = True

DIGEST = "ghcr.io/starck43/social-media-ai@sha256:" + "a" * 64


def _copy_installer(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "scripts/ops").mkdir(parents=True)
    (repo / "docker").mkdir()
    shutil.copy2(ROOT / "scripts/ops/selfhost_install.py", repo / "scripts/ops/selfhost_install.py")
    (repo / "scripts/ops/deploy_vps.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (repo / "scripts/ops/production_compose.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (repo / "scripts/ops/staging_compose.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (repo / "docker/docker-compose.production.yml").write_text("services: {}\n", encoding="utf-8")
    (repo / "docker/docker-compose.staging.yml").write_text("services: {}\n", encoding="utf-8")
    return repo


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(repo / "scripts/ops/selfhost_install.py"), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def test_default_target_and_production_scheduler():
    args = installer.parse_args([])
    assert args.target == "production"
    assert installer.PROFILES["production"]["scheduler"] == "true"
    assert installer.PROFILES["staging"]["scheduler"] == "false"


def test_image_reference_is_normalised_and_registry_bound():
    assert installer.normalize_image_ref("sha-" + "b" * 40) == ("ghcr.io/starck43/social-media-ai:sha-" + "b" * 40)
    assert installer.normalize_image_ref(DIGEST) == DIGEST
    for rejected in (
        "docker.io/starck43/social-media-ai:latest",
        "ghcr.io/other/social-media-ai@sha256:" + "c" * 64,
        "ghcr.io/starck43/social-media-ai",
    ):
        with pytest.raises(installer.InstallError):
            installer.normalize_image_ref(rejected)


def test_digest_parsing_requires_the_immutable_ghcr_reference():
    output = "ghcr.io/starck43/social-media-ai@sha256:" + "d" * 64 + "\n"
    assert installer.parse_digest("tag", output) == output.strip()
    with pytest.raises(installer.InstallError):
        installer.parse_digest("tag", "ghcr.io/starck43/social-media-ai:sha-deadbeef")


def test_unpublished_commit_suggests_an_explicit_image(monkeypatch):
    monkeypatch.setattr(installer, "head_image_ref", lambda: installer.GHCR_REPO + ":sha-" + "0" * 40)

    def fail(*_args, **_kwargs):
        raise installer.InstallError("manifest unknown")

    monkeypatch.setattr(installer, "docker", fail)
    with pytest.raises(installer.InstallError, match="--image"):
        installer.resolve_image(None, dry_run=False)


def test_env_file_is_private_and_never_overwritten(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "ROOT", tmp_path)
    path = installer.write_env("production", "ENVIRONMENT=production\n")
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(installer.InstallError):
        installer.write_env("production", "ENVIRONMENT=production\n")


def test_resume_refuses_a_completed_install(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "ROOT", tmp_path)
    env_file = tmp_path / ".env.production"
    env_file.write_text("ENVIRONMENT=production\n", encoding="utf-8")
    env_file.chmod(0o600)
    (tmp_path / ".deployed-image.production").write_text(DIGEST + "\n", encoding="utf-8")
    with pytest.raises(installer.InstallError, match="already completed"):
        installer.existing_install("production", True)


def test_resume_needs_the_previous_env_file(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "ROOT", tmp_path)
    with pytest.raises(installer.InstallError, match="interrupted install"):
        installer.existing_install("production", True)


def test_overlapping_host_network_is_treated_as_used():
    used = {ipaddress.ip_network("172.30.40.0/22")}
    assert installer.pick_subnet(used, "172.30.42.0/24", False) == ipaddress.ip_network("172.30.0.0/24")
    with pytest.raises(installer.InstallError, match="overlaps"):
        installer.pick_subnet(used, "172.30.42.0/24", True)


def test_missing_docker_is_refused(monkeypatch):
    monkeypatch.setattr(installer.shutil, "which", lambda _name: None)
    with pytest.raises(installer.InstallError, match="Docker is required"):
        installer.check_runtime_dependencies()


def test_non_interactive_shell_is_refused_before_any_pull(monkeypatch):
    monkeypatch.setattr(installer.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(
        installer.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, "", "")
    )
    monkeypatch.setattr(installer, "interactive_terminal", lambda: False)
    with pytest.raises(installer.InstallError, match="interactive"):
        installer.check_runtime_dependencies()


def test_production_steps_use_one_migration_and_the_approved_digest():
    steps = installer.step_commands("production", DIGEST)
    titles = [title for title, _command, _env in steps]
    assert titles == [
        "Start PostgreSQL and Redis",
        "Apply one reviewed migration",
        "Create the first platform owner",
        "Deploy API and proxy and verify readiness",
    ]
    commands = [command for _title, command, _env in steps]
    assert sum("alembic" in command for command in commands) == 1
    assert commands[1][-3:] == ["alembic", "upgrade", "head"]
    assert steps[3][2]["APP_IMAGE"] == steps[3][2]["PRODUCTION_MIGRATIONS_APPROVED_IMAGE"] == DIGEST
    assert commands[3][-1] == DIGEST

    staging = installer.step_commands("staging", DIGEST)
    assert len(staging) == 1
    assert staging[0][1][-2:] == ["staging", DIGEST]


def _fake_docker(tmp_path: Path) -> tuple[Path, Path]:
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir(exist_ok=True)
    docker = binary_dir / "docker"
    docker.write_text('#!/usr/bin/env bash\nprintf \'%s\\n\' "$*" >> "${DOCKER_LOG:?}"\nexit 0\n', encoding="utf-8")
    docker.chmod(0o755)
    return binary_dir, tmp_path / "docker.log"


def _wrapper_repo(tmp_path: Path, target: str) -> Path:
    repo = tmp_path / "repo"
    (repo / "scripts/ops").mkdir(parents=True)
    (repo / "docker").mkdir()
    shutil.copy2(ROOT / "scripts/ops" / f"{target}_compose.sh", repo / "scripts/ops" / f"{target}_compose.sh")
    shutil.copy2(ROOT / "docker" / f"docker-compose.{target}.yml", repo / "docker" / f"docker-compose.{target}.yml")
    values = installer.env_values(
        target,
        password="f" * 64,
        secret_key="s" * 80,
        credentials_key=base64.urlsafe_b64encode(b"k" * 32).decode(),
        public_url="https://app.example.com",
        subnet=ipaddress.ip_network(installer.PROFILES[target]["preferred_subnet"]),
    )
    env_file = repo / f".env.{target}"
    env_file.write_text(installer.render_env(target, values), encoding="utf-8")
    env_file.chmod(0o600)
    return repo


@pytest.mark.parametrize("target", ["production", "staging"])
def test_generated_env_passes_the_real_wrapper_validation(tmp_path, target):
    repo = _wrapper_repo(tmp_path, target)
    binary_dir, log = _fake_docker(tmp_path)
    env = {
        **os.environ,
        "PATH": f"{binary_dir}{os.pathsep}{os.environ['PATH']}",
        "DOCKER_LOG": str(log),
        "APP_IMAGE": DIGEST,
    }
    result = subprocess.run(
        ["bash", str(repo / "scripts/ops" / f"{target}_compose.sh"), "config", "--quiet"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "compose" in log.read_text(encoding="utf-8")


def test_proxy_address_comes_from_the_subnet_and_tiny_subnets_are_rejected():
    subnet = ipaddress.ip_network("172.30.42.0/24")
    assert installer.proxy_ip(subnet) == ipaddress.ip_address("172.30.42.2")
    with pytest.raises(installer.InstallError):
        installer.proxy_ip(ipaddress.ip_network("172.30.42.0/31"))


def test_documented_subnet_is_used_until_it_collides():
    preferred = ipaddress.ip_network("172.30.42.0/24")
    assert installer.pick_subnet(set(), "172.30.42.0/24", False) == preferred
    used = {preferred, ipaddress.ip_network("172.30.0.0/24")}
    assert installer.pick_subnet(used, "172.30.42.0/24", False) == ipaddress.ip_network("172.30.1.0/24")
    with pytest.raises(installer.InstallError):
        installer.pick_subnet(used, "172.30.42.0/24", True)


def test_production_env_has_every_key_the_wrapper_requires():
    values = installer.env_values(
        "production",
        password="e" * 64,
        secret_key="s" * 80,
        credentials_key=base64.urlsafe_b64encode(b"k" * 32).decode(),
        public_url="https://app.example.com",
        subnet=ipaddress.ip_network("172.30.42.0/24"),
    )
    rendered = installer.render_env("production", values)
    parsed = dict(line.split("=", 1) for line in rendered.splitlines() if line and not line.startswith("#"))
    required = {
        "ENVIRONMENT",
        "DEBUG",
        "SECRET_KEY",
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
    }
    assert required <= parsed.keys()
    assert parsed["POSTGRES_URL"] == "postgresql+asyncpg://social_ai:" + "e" * 64 + "@db:5432/social_ai"
    assert parsed["NGINX_CONTAINER_IP"] == "172.30.42.2"
    assert "replace-with-" not in rendered


def test_staging_env_contains_only_the_documented_keys():
    values = installer.env_values(
        "staging",
        password="f" * 64,
        secret_key="s" * 80,
        credentials_key=base64.urlsafe_b64encode(b"k" * 32).decode(),
        public_url="https://stage.example.com",
        subnet=ipaddress.ip_network("172.30.43.0/24"),
    )
    rendered = installer.render_env("staging", values)
    parsed = {line.split("=", 1)[0] for line in rendered.splitlines() if line and not line.startswith("#")}
    assert parsed == set(installer.STAGING_ENV_KEYS)
    assert values["SCHEDULER_ENABLED"] == "false"


def test_public_url_and_fernet_key_are_validated():
    assert installer.validate_public_url("", "production") == ""
    with pytest.raises(installer.InstallError):
        installer.validate_public_url("", "staging")
    with pytest.raises(installer.InstallError):
        installer.validate_public_url("https://app.example.com/path", "production")
    key = base64.urlsafe_b64encode(b"k" * 32).decode()
    assert installer.validate_fernet_key(key) == key
    with pytest.raises(installer.InstallError):
        installer.validate_fernet_key("not-a-key")


def test_dry_run_prints_the_plan_and_writes_nothing(tmp_path):
    repo = _copy_installer(tmp_path)
    result = _run(repo, "--dry-run", "--image", DIGEST, "--public-url", "https://app.example.com")
    assert result.returncode == 0, result.stderr
    assert "Self-host installation plan" in result.stdout
    assert "scripts.setup.first_install" in result.stdout
    assert (repo / ".env.production").exists() is False


def test_existing_env_file_is_refused_without_resume(tmp_path):
    repo = _copy_installer(tmp_path)
    env_file = repo / ".env.production"
    env_file.write_text("ENVIRONMENT=production\n", encoding="utf-8")
    env_file.chmod(0o600)
    result = _run(repo, "--dry-run", "--image", DIGEST)
    assert result.returncode == 2
    assert "already exists" in result.stderr


def test_runtime_option_is_production_only(tmp_path):
    repo = _copy_installer(tmp_path)
    result = _run(
        repo,
        "--dry-run",
        "--target",
        "staging",
        "--runtime",
        "--public-url",
        "https://stage.example.com",
        "--image",
        DIGEST,
    )
    assert result.returncode == 2
    assert "production target only" in result.stderr


def test_dry_run_resume_uses_the_existing_env_file(tmp_path):
    repo = _copy_installer(tmp_path)
    env_file = repo / ".env.staging"
    env_file.write_text("ENVIRONMENT=production\n", encoding="utf-8")
    env_file.chmod(0o600)
    result = _run(repo, "--dry-run", "--resume", "--target", "staging", "--image", DIGEST)
    assert result.returncode == 0, result.stderr
    assert "from the existing env file" in result.stdout


def test_installer_source_never_accepts_a_password_argument():
    source = (ROOT / "scripts/ops/selfhost_install.py").read_text(encoding="utf-8")
    assert "--password" not in source
    assert "scripts.setup.first_install" in source
