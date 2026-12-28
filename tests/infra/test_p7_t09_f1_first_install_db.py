"""Run only on a disposable database with reference catalogs and no accounts."""

import asyncio
import os

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.hashing import verify_password
from app.models import PlatformRole, Tenant, TenantUser, User, WorkspaceRole
from app.models.identity.role import role_permission
from app.models.tenancy.workspace_role import workspace_role_permission
from scripts.setup import first_install as install

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.tenancy,
    pytest.mark.skipif(os.getenv("P7_FIRST_INSTALL_DB") != "1", reason="requires disposable p7_first_install database"),
]


async def _accounts():
    async with async_session_maker() as db:
        return (await db.execute(select(User.id, User.username, User.role_id, User.hashed_password))).all()


async def _grants():
    async with async_session_maker() as db:
        return [set((await db.execute(select(table))).all()) for table in (role_permission, workspace_role_permission)]


async def _race():
    # Hold the actual installer lock until both transactions have passed the
    # unlocked empty-account check. A sequential second invocation cannot pass.
    attempts = []
    try:
        async with async_session_maker() as gate, gate.begin():
            params = {"ns": install.LOCK_NAMESPACE, "key": install.LOCK_KEY}
            await gate.execute(text("SELECT pg_advisory_xact_lock(:ns, :key)"), params)
            for _ in range(2):
                attempts.append(asyncio.create_task(install.initialize_first_install()))
                async with asyncio.timeout(60):
                    while True:
                        for task in attempts:
                            if task.done():
                                await task
                                pytest.fail("installer returned before taking its transaction lock")
                        waiting = await gate.scalar(
                            text(
                                "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted "
                                "AND database=(SELECT oid FROM pg_database WHERE datname=current_database()) "
                                "AND classid=:ns AND objid=:key AND objsubid=2"
                            ),
                            params,
                        )
                        if waiting == len(attempts):
                            break
                        await asyncio.sleep(0.05)
        await asyncio.wait_for(asyncio.gather(*attempts), timeout=60)
    finally:
        for task in attempts:
            task.cancel()
        await asyncio.gather(*attempts, return_exceptions=True)


async def test_first_install_lifecycle(monkeypatch):
    async with async_session_maker() as db:
        assert settings.DB_SCHEMA == "test_schema"
        assert await db.scalar(text("SELECT current_database()")) == "p7_first_install"
        assert not settings.USER_SERVICE_PLANS_ENABLED
        assert not await _accounts()
        assert await db.scalar(select(Tenant.id)) is None
        role = await db.scalar(select(PlatformRole.id).where(PlatformRole.codename == "user"))
        assert role is not None

    # A populated installation cannot be claimed through the bootstrap command.
    async with async_session_maker() as db, db.begin():
        ordinary = User(username="ordinary", email="ordinary@example.invalid", role_id=role, hashed_password="disabled")
        db.add(ordinary)
        await db.flush()
        ordinary_id = ordinary.id
    before = await _accounts()
    with pytest.raises(install.FirstInstallError, match="Accounts exist"):
        await install.initialize_first_install()
    assert await _accounts() == before

    async with async_session_maker() as db, db.begin():
        await db.execute(delete(User).where(User.id == ordinary_id))
        # Inject a database failure in the last write, after account and workspace flush.
        await db.execute(text("ALTER TABLE test_schema.tenant_users ADD CONSTRAINT p7_refuse_membership CHECK (false)"))

    # Only terminal I/O is simulated.
    names = iter(["Rollback", "Workspace A", "Workspace B"])
    password = "OnlyForTests_93!"
    monkeypatch.setattr(install.sys.stdin, "isatty", lambda: True)
    answers = iter(value for i, name in enumerate(names) for value in (f"account{i}", f"a{i}@example.invalid", name))
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr(install.getpass, "getpass", lambda prompt: password)
    try:
        with pytest.raises(IntegrityError, match="p7_refuse_membership"):
            await install.initialize_first_install()
        assert not await _accounts()
        async with async_session_maker() as db:
            assert await db.scalar(select(Tenant.id)) is None
            assert await db.scalar(select(TenantUser.id)) is None
    finally:
        async with async_session_maker() as db, db.begin():
            await db.execute(text("ALTER TABLE test_schema.tenant_users DROP CONSTRAINT p7_refuse_membership"))

    await _race()
    accounts = await _accounts()
    (owner,) = accounts
    assert owner.username in {"account1", "account2"}
    assert verify_password(password, owner.hashed_password)
    async with async_session_maker() as db:
        assert owner.role_id == await db.scalar(select(PlatformRole.id).where(PlatformRole.codename == "superuser"))
        workspace = (await db.execute(select(Tenant.id, Tenant.plan_holder_user_id, Tenant.slug))).one()
        assert workspace.plan_holder_user_id == owner.id
        assert workspace.slug == {"account1": "workspace-a", "account2": "workspace-b"}[owner.username]
        member = (await db.execute(select(TenantUser.user_id, TenantUser.tenant_id, TenantUser.role_id))).one()
        assert (member.user_id, member.tenant_id) == (owner.id, workspace.id)
        assert member.role_id == await db.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "owner"))

    grants = await _grants()
    assert all(grants)
    await install.initialize_first_install()
    assert await _accounts() == accounts
    assert await _grants() == grants
    async with async_session_maker() as db:
        assert (await db.execute(select(Tenant.id, Tenant.plan_holder_user_id, Tenant.slug))).one() == workspace
        assert (await db.execute(select(TenantUser.user_id, TenantUser.tenant_id, TenantUser.role_id))).one() == member
