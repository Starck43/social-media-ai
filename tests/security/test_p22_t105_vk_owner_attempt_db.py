"""Real private PostgreSQL, root conftest, no URLs, tokens or provider I/O."""

import asyncio
import os
import stat
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker as sessions
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import Tenant, TenantUser
from app.models.managers.tenant_manager import TenantUserManager
from app.services.social import vk_owner_attempt as contract

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def logins(monkeypatch):
    opt_in = os.environ.get("T105_ATTEMPT_ROOT")
    if not opt_in:
        pytest.skip("dedicated owner-attempt fixture not requested")
    root = Path(opt_in).resolve(strict=True)
    assert root.name.startswith("t105-owner-attempt-")
    for path in (root, root / "data", root / "socket"):
        info = path.lstat()
        assert stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
    url = make_url(settings.POSTGRES_URL)
    assert settings.DB_SCHEMA == "t12_drill"
    assert url.database == contract.DATABASE and url.host is None and url.query["host"] == str(root / "socket")
    assert url.password is None and url.username == "fixture_setup"
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", True)
    monkeypatch.setattr(settings, "VK_APP_ID", "42")
    monkeypatch.setattr(settings, "VK_REDIRECT_URI", "https://example.invalid/oauth/complete")
    async with async_session_maker() as db:
        assert await db.scalar(
            text(
                "SELECT current_database() = 't105_owner_attempts' AND inet_server_addr() IS NULL "
                "AND current_setting('cluster_name') = 't105_owner_attempt_fixture' "
                "AND current_setting('listen_addresses') = ''"
            )
        )
        assert Path(await db.scalar(text("SHOW data_directory"))).resolve() == root / "data"
        assert (await db.scalars(text("SELECT version_num FROM t12_drill.alembic_version"))).all() == [
            "p22t105_owner_attempt"
        ]

    @asynccontextmanager
    async def login(role):
        assert role in (contract.ACTOR_ROLE, contract.ATTESTOR_ROLE)
        engine = create_async_engine(url.set(username=role), poolclass=NullPool, hide_parameters=True)
        try:
            async with sessions(engine)() as db, db.begin():
                assert await db.scalar(text("SELECT session_user")) == role
                yield db
        finally:
            await engine.dispose()

    return login


@pytest.fixture
async def attempt(logins, workspace):
    with workspace.scope():
        async with logins(contract.ACTOR_ROLE) as db:
            attempt_id = await contract.open_fixture_attempt(db)
    sc = contract.SCHEMA
    try:
        yield attempt_id
    finally:
        async with async_session_maker() as db, db.begin():
            await db.execute(text(f"DELETE FROM {sc}.receipts WHERE attempt_id = :id"), {"id": attempt_id})
            await db.execute(text(f"DELETE FROM {sc}.attempts WHERE id = :id"), {"id": attempt_id})


async def attest(logins, workspace, attempt, *, tenant_idx=0):
    async with logins(contract.ATTESTOR_ROLE) as db:
        await db.execute(
            text(
                f"INSERT INTO {contract.SCHEMA}.receipts (attempt_id, tenant_id, owner_id, policy_pin) "
                "VALUES (:id, :tenant, :owner, :pin)"
            ),
            {
                "id": attempt,
                "tenant": workspace.tenants[tenant_idx].id,
                "owner": workspace.user.id,
                "pin": contract.policy_pin(),
            },
        )


async def consumed(attempt):
    async with async_session_maker() as db:
        row = (
            await db.execute(
                text(f"SELECT consumed_at FROM {contract.SCHEMA}.attempts WHERE id = :id"), {"id": attempt}
            )
        ).one()
        return row.consumed_at is not None


async def finish(logins, workspace, attempt, *, scope=0):
    with workspace.scope(scope):
        async with logins(contract.ACTOR_ROLE) as db:
            assert await contract.finish_fixture_attempt(db, attempt) is None


async def test_receipt_separation_and_committed_single_use(logins, workspace, attempt):
    async with logins(contract.ACTOR_ROLE) as db:
        allowed = await db.scalar(
            text(
                "SELECT has_any_column_privilege(current_user, 't105_attempt_stage.receipts', 'INSERT, UPDATE') "
                "OR has_table_privilege(current_user, 't105_attempt_stage.receipts', 'DELETE, TRUNCATE, TRIGGER') "
                "OR pg_has_role(current_user, 't105_attempt_fixture', 'MEMBER')"
            )
        )
        assert allowed is False
    with pytest.raises(contract.AttemptHeld, match="owner_attempt_unavailable"):
        await finish(logins, workspace, attempt)
    assert not await consumed(attempt)
    await attest(logins, workspace, attempt)
    await finish(logins, workspace, attempt)
    assert await consumed(attempt)
    # New engine and direct physical session, not a connection from either
    # prior transaction. This is not a PostgreSQL server restart.
    with pytest.raises(contract.AttemptHeld, match="owner_attempt_unavailable"):
        await finish(logins, workspace, attempt)


async def test_competing_commits_and_rollback(logins, workspace, attempt):
    await attest(logins, workspace, attempt)
    with pytest.raises(RuntimeError, match="fixture rollback"):
        with workspace.scope():
            async with logins(contract.ACTOR_ROLE) as db:
                await contract.finish_fixture_attempt(db, attempt)
                assert not await consumed(attempt)
                raise RuntimeError("fixture rollback")
    assert not await consumed(attempt)

    async def try_once():
        try:
            await finish(logins, workspace, attempt)
            return True
        except contract.AttemptHeld:
            return False

    assert sorted(await asyncio.gather(try_once(), try_once())) == [False, True]
    assert await consumed(attempt)


@pytest.mark.parametrize(
    "scenario", ["actor_in_other_workspace", "receipt_for_other_workspace", "changed_app", "expired"]
)
async def test_mismatched_or_stale_attempt_is_not_consumed(logins, workspace, attempt, monkeypatch, scenario):
    await attest(logins, workspace, attempt, tenant_idx=int(scenario == "receipt_for_other_workspace"))
    if scenario == "changed_app":
        monkeypatch.setattr(settings, "VK_APP_ID", "43")
    elif scenario == "expired":
        # Dedicated fixture administrator creates the end-of-window condition;
        # the continuation principal cannot rewrite these fields.
        async with async_session_maker() as db, db.begin():
            await db.execute(
                text(
                    f"UPDATE {contract.SCHEMA}.attempts SET created_at = now() - interval '11 min', "
                    "expires_at = now() - interval '1 min' WHERE id = :id"
                ),
                {"id": attempt},
            )
    with pytest.raises(contract.AttemptHeld, match="owner_attempt_unavailable"):
        await finish(logins, workspace, attempt, scope=int(scenario == "actor_in_other_workspace"))
    assert not await consumed(attempt)


async def test_canonical_role_change_revokes_continuation(logins, workspace, attempt):
    await attest(logins, workspace, attempt)
    tenant = workspace.tenants[0].id
    async with async_session_maker() as db, db.begin():
        original = await db.scalar(
            select(TenantUser).filter_by(tenant_id=tenant, user_id=workspace.user.id, channel="web")
        )
        await db.execute(
            update(TenantUser)
            .filter_by(tenant_id=tenant, user_id=workspace.other_user.id, channel="web")
            .values(role_id=original.role_id)
        )
    with tenant_scope(tenant), permission_scope(workspace.other_user, is_owner=True):
        with pytest.raises(contract.AttemptHeld, match="owner_attempt_unavailable"):
            async with logins(contract.ACTOR_ROLE) as db:
                await contract.finish_fixture_attempt(db, attempt)
        assert not await consumed(attempt)
        assert await TenantUserManager().change_member_role(
            tenant_id=tenant, membership_id=original.id, role_id=workspace.viewer_role
        )
    with pytest.raises(contract.AttemptHeld, match="owner_attempt_identity_unavailable"):
        await finish(logins, workspace, attempt)
    assert not await consumed(attempt)


async def test_legacy_or_ambient_identity_is_held(logins, workspace, attempt, monkeypatch):
    await attest(logins, workspace, attempt)
    with pytest.raises(contract.AttemptHeld, match="owner_attempt_identity_unavailable"):
        async with logins(contract.ACTOR_ROLE) as db:
            await contract.finish_fixture_attempt(db, attempt)
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    with pytest.raises(contract.AttemptHeld, match="owner_attempt_fixture_unavailable"):
        await finish(logins, workspace, attempt)
    assert not await consumed(attempt)


async def test_existing_workspace_writer_holds_the_attempt(logins, workspace, attempt):
    await attest(logins, workspace, attempt)
    # A canonical writer already holds this row. The scoped continuation must
    # return HOLD, without marking a receipt or waiting for the writer to finish.
    async with async_session_maker() as db, db.begin():
        assert (
            await db.scalar(select(Tenant.id).where(Tenant.id == workspace.tenants[0].id).with_for_update())
            == workspace.tenants[0].id
        )
        with pytest.raises(contract.AttemptHeld, match="owner_attempt_contended"):
            await finish(logins, workspace, attempt)
        assert not await consumed(attempt)
    await finish(logins, workspace, attempt)
    assert await consumed(attempt)
