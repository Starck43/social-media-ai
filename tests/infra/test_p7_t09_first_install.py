from __future__ import annotations

import io
import re
from unittest.mock import AsyncMock

import pytest

from scripts.setup import first_install

# Every test here doubles the database session or reads source text; none opens
# a connection, so the module may run without the seeded suite schema.
__source_only__ = True


class _SessionContext:
    def __init__(self, scalar_values):
        self.scalar = AsyncMock(side_effect=scalar_values)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


@pytest.fixture
def catalogs(monkeypatch):
    """Replace the catalog writers with call-recording doubles."""
    from scripts.setup import permissions, roles

    calls = {"roles": 0, "model_types": 0, "permissions": 0, "defaults": 0}

    async def roles_seed():
        calls["roles"] += 1

    async def model_types_seed():
        calls["model_types"] += 1

    async def permissions_seed():
        calls["permissions"] += 1

    async def defaults_seed():
        calls["defaults"] += 1

    monkeypatch.setattr(roles, "seed_roles_async", roles_seed)
    monkeypatch.setattr(permissions, "_seed_model_types", model_types_seed)
    monkeypatch.setattr(permissions, "_seed_permissions", permissions_seed)
    monkeypatch.setattr(first_install.RolePermissionService, "assign_default_permissions", defaults_seed)
    monkeypatch.setattr(first_install, "_seed_role_grants", lambda: calls.__setitem__("grants", True))
    monkeypatch.setattr(first_install, "_owner_input", lambda: pytest.fail("must not prompt"))
    return calls


@pytest.mark.asyncio
async def test_existing_owner_refreshes_only_catalogs(monkeypatch, catalogs, capsys):
    from app.core import database

    session = _SessionContext(["existing-owner"])
    monkeypatch.setattr(database, "async_session_maker", lambda: session)

    await first_install.initialize_first_install()

    assert catalogs == {"roles": 1, "model_types": 1, "permissions": 1, "defaults": 1}
    assert "grants" not in catalogs
    assert session.scalar.await_count == 1
    output = capsys.readouterr().out
    assert "no account or grant changes made" in output


@pytest.mark.asyncio
async def test_existing_accounts_without_owner_fail_closed_after_catalogs(monkeypatch, catalogs):
    from app.core import database

    session = _SessionContext([None, 1])
    monkeypatch.setattr(database, "async_session_maker", lambda: session)

    with pytest.raises(first_install.FirstInstallError, match="refusing to guess"):
        await first_install.initialize_first_install()

    assert catalogs["roles"] == 1
    assert "grants" not in catalogs
    assert session.scalar.await_count == 2


def test_noninteractive_first_install_refuses_without_exposing_password(monkeypatch):
    monkeypatch.setattr(first_install.sys, "stdin", io.StringIO("not a tty"))

    with pytest.raises(first_install.FirstInstallError, match="interactive SSH terminal"):
        first_install._owner_input()


def test_owner_credentials_are_prompted_and_confirmed_without_argv(monkeypatch):
    monkeypatch.setattr(first_install.sys, "stdin", type("TTY", (), {"isatty": lambda self: True})())
    values = iter(["owner", "owner@example.test", "Test Workspace"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(values))
    passwords = iter(["StrongPass123", "StrongPass123"])
    monkeypatch.setattr(first_install.getpass, "getpass", lambda _prompt: next(passwords))

    assert first_install._owner_input() == (
        "owner",
        "owner@example.test",
        "Test Workspace",
        "StrongPass123",
    )


def test_owner_password_mismatch_is_rejected(monkeypatch):
    monkeypatch.setattr(first_install.sys, "stdin", type("TTY", (), {"isatty": lambda self: True})())
    values = iter(["owner", "owner@example.test", "Test Workspace"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(values))
    passwords = iter(["StrongPass123", "DifferentPass456"])
    monkeypatch.setattr(first_install.getpass, "getpass", lambda _prompt: next(passwords))

    with pytest.raises(first_install.FirstInstallError, match="do not match"):
        first_install._owner_input()


def test_alembic_receives_a_synchronous_driver_url():
    from pathlib import Path

    from sqlalchemy import create_engine

    from app.core.database import sync_database_url

    asyncpg_url = "postgresql+asyncpg://user:secret@db:5432/app"
    assert sync_database_url(asyncpg_url) == "postgresql+psycopg://user:secret@db:5432/app"
    assert sync_database_url("postgresql://user:secret@db:5432/app") == "postgresql+psycopg://user:secret@db:5432/app"
    engine = create_engine(sync_database_url(asyncpg_url))
    try:
        assert engine.dialect.driver == "psycopg"
    finally:
        engine.dispose()

    # Alembic builds a sync engine: handing it the raw asyncpg URL fails with
    # MissingGreenlet before the first revision runs.
    assert "sync_database_url(settings.POSTGRES_URL)" in Path("migrations/env.py").read_text()


def test_deploy_runs_bootstrap_only_for_stage_after_migration_before_api_start():
    from pathlib import Path

    script = Path("scripts/ops/deploy_vps.sh").read_text()
    stage = re.search(r"(?ms)^  staging\)\n(.*?)^    ;;$", script).group(1)
    production = re.search(r"(?ms)^  production\)\n(.*?)^    ;;$", script).group(1)
    assert stage.index("alembic upgrade head") < stage.index("scripts.setup.first_install")
    assert stage.index("alembic upgrade head") < stage.index("python -m scripts.setup.first_install")
    assert stage.index("python -m scripts.setup.first_install") < stage.index("--force-recreate api")
    assert "scripts.setup.first_install" not in production
