"""Prove protected staged storage across separate private PostgreSQL logins."""

import os
import stat
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.fernet import Fernet
from sqlalchemy import select, text, update
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import TenantUser, UserCredential
from app.models.identity.vk_finalization_stage import ATTESTOR, DATABASE, FINALIZER, finalized_facts, witnesses
from app.models.managers.tenant_manager import TenantUserManager
from app.models.managers.user_credential_manager import user_credentials
from app.services.social.vk_finalization_stage import FinalizationHeld, stage_fixture_finalization
from migrations.versions import p22t105_fact_stage as edge
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
_VAULT = UserCredential.__table__


@dataclass(frozen=True, repr=False)
class Target:
    url: URL

    @asynccontextmanager
    async def login(self, role):
        if role not in (ATTESTOR, FINALIZER):
            raise ValueError("not a fixture login")
        engine = create_async_engine(self.url.set(username=role), poolclass=NullPool, hide_parameters=True)
        try:
            async with async_sessionmaker(engine)() as db, db.begin():
                assert await db.scalar(text("SELECT session_user")) == role
                yield db
        finally:
            await engine.dispose()


@pytest.fixture
async def target():
    opt_in = os.environ.get("T105_FACT_STAGE_ROOT")
    if not opt_in:
        pytest.skip("dedicated finalization fixture not requested")
    root = Path(opt_in).resolve(strict=True)
    socket = (root / "socket").resolve(strict=True)
    assert root.name.startswith("t105-finalization-") and socket.parent == root
    for path in (root, socket, root / "data"):
        info = path.stat()
        assert stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not (info.st_mode & 0o077)
    url = make_url(settings.POSTGRES_URL)
    assert url.database == DATABASE and url.host is None and url.query["host"] == str(socket)
    assert url.password is None and url.username not in (ATTESTOR, FINALIZER)
    assert require_isolated_schema() == "t12_drill"
    async with async_session_maker() as db:
        assert await db.scalar(
            text(
                "SELECT current_database() = 't105_finalized_stage' AND inet_server_addr() IS NULL "
                "AND current_setting('listen_addresses') = ''"
            )
        )
        assert Path(await db.scalar(text("SHOW data_directory"))).resolve() == root / "data"
        assert (await db.scalars(text("SELECT version_num FROM t12_drill.alembic_version"))).all() == [
            "p22t105_fact_stage"
        ]
    return Target(url)


@dataclass(frozen=True, repr=False)
class Attempt:
    target: Target
    id: UUID
    credential: int
    generation: UUID
    replacement: str
    original: str
    mode: str

    async def observe(self):
        async with async_session_maker() as db:
            generation = await db.scalar(select(_VAULT.c.vk_search_generation).where(_VAULT.c.id == self.credential))
            fact = (
                await db.execute(select(finalized_facts).where(finalized_facts.c.attempt_id == self.id))
            ).one_or_none()
            return generation, fact


@pytest.fixture
async def attempt(target, workspace, request):
    mode = getattr(request, "param", "active")
    owner_id = workspace.other_user.id if mode == "revoked" else workspace.user.id
    witness_minutes = -1 if mode == "expired" else 5
    key = Fernet(Fernet.generate_key())
    old = key.encrypt(b"synthetic old vault material").decode()
    new = key.encrypt(b"synthetic new vault material").decode()
    attempt_id = uuid4()
    credential = await user_credentials.create(
        user_id=owner_id, platform="vk", kind="user_token", meta={}, secret_encrypted=old
    )
    try:
        async with async_session_maker() as db:
            generation = await db.scalar(select(_VAULT.c.vk_search_generation).where(_VAULT.c.id == credential.id))
        assert isinstance(generation, UUID)
        async with target.login(ATTESTOR) as db:
            await db.execute(
                witnesses.insert().values(
                    attempt_id=attempt_id,
                    tenant_id=workspace.tenants[0].id,
                    owner_id=owner_id,
                    credential_id=credential.id,
                    expected_generation=generation,
                    subject_id=42002,
                    app_id="42001",
                    method="newsfeed.search",
                    policy_revision=uuid4(),
                    effective_scopes=["fixture.scope"],
                    required_scopes=["fixture.scope"],
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=witness_minutes),
                )
            )
        yield Attempt(target, attempt_id, credential.id, generation, new, old, mode)
    finally:
        # The isolated database owner controls cleanup, not either restricted
        # principal. No credential or fixture record from another test is touched.
        async with async_session_maker() as db, db.begin():
            await db.execute(finalized_facts.delete().where(finalized_facts.c.attempt_id == attempt_id))
            await db.execute(witnesses.delete().where(witnesses.c.attempt_id == attempt_id))
            await db.execute(_VAULT.delete().where(_VAULT.c.id == credential.id))


async def test_independent_login_provenance_and_commit(attempt):
    async with attempt.target.login(FINALIZER) as db:
        await stage_fixture_finalization(db, attempt_id=attempt.id, synthetic_ciphertext=attempt.replacement)
        assert await attempt.observe() == (attempt.generation, None)
    generation, fact = await attempt.observe()
    assert (
        generation != attempt.generation and fact.generation == generation and fact.credential_id == attempt.credential
    )
    assert fact.membership_basis == "point_in_time_only"
    async with async_session_maker() as db:
        attested_by = await db.scalar(select(witnesses.c.attested_by).where(witnesses.c.attempt_id == attempt.id))
        role_names = set(
            await db.scalars(
                text("SELECT rolname FROM pg_roles WHERE oid IN (:a, :f)").bindparams(
                    a=attested_by, f=fact.finalized_by
                )
            )
        )
        assert role_names == {ATTESTOR, FINALIZER} and attested_by != fact.finalized_by
        assert (
            await db.scalar(
                select(_VAULT.c.id).where(
                    _VAULT.c.id == attempt.credential, _VAULT.c.secret_encrypted == attempt.replacement
                )
            )
            == attempt.credential
        )
    async with attempt.target.login(FINALIZER) as db:
        with pytest.raises(FinalizationHeld, match="already finalized"):
            await stage_fixture_finalization(db, attempt_id=attempt.id, synthetic_ciphertext=attempt.replacement)
    assert await attempt.observe() == (generation, fact)


async def test_outer_rollback_restores_real_generation_and_no_fact(attempt):
    class Abort(Exception):
        pass

    with pytest.raises(Abort):
        async with attempt.target.login(FINALIZER) as db:
            await stage_fixture_finalization(db, attempt_id=attempt.id, synthetic_ciphertext=attempt.replacement)
            assert await attempt.observe() == (attempt.generation, None)
            raise Abort
    assert await attempt.observe() == (attempt.generation, None)


async def test_attestor_and_fixture_admin_are_not_service_finalizers(attempt):
    # The fixture admin is outside the DB trust model but cannot enter this
    # service merely because it owns the database or presents a valid UUID.
    async with async_session_maker() as db, db.begin():
        with pytest.raises(FinalizationHeld, match="independent fixture login"):
            await stage_fixture_finalization(db, attempt_id=attempt.id, synthetic_ciphertext=attempt.replacement)
    async with attempt.target.login(ATTESTOR) as db:
        with pytest.raises(FinalizationHeld, match="independent fixture login"):
            await stage_fixture_finalization(db, attempt_id=attempt.id, synthetic_ciphertext=attempt.replacement)
    assert await attempt.observe() == (attempt.generation, None)


async def test_absent_witness_and_changed_generation_do_not_stage(attempt):
    async with attempt.target.login(FINALIZER) as db:
        with pytest.raises(FinalizationHeld, match="no independently stored"):
            await stage_fixture_finalization(db, attempt_id=uuid4(), synthetic_ciphertext=attempt.replacement)
    assert await attempt.observe() == (attempt.generation, None)
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(_VAULT).where(_VAULT.c.id == attempt.credential).values(label="ordinary synthetic edit")
        )
    new_generation, _ = await attempt.observe()
    assert new_generation != attempt.generation
    async with attempt.target.login(FINALIZER) as db:
        with pytest.raises(FinalizationHeld, match="stale, expired"):
            await stage_fixture_finalization(db, attempt_id=attempt.id, synthetic_ciphertext=attempt.replacement)
    assert await attempt.observe() == (new_generation, None)


async def test_populated_stage_inverse_refuses_without_changing_fact(attempt):
    async with attempt.target.login(FINALIZER) as db:
        await stage_fixture_finalization(db, attempt_id=attempt.id, synthetic_ciphertext=attempt.replacement)
    committed = await attempt.observe()
    assert committed[1] is not None

    def inverse(connection):
        with Operations.context(MigrationContext.configure(connection)):
            edge.downgrade()

    with pytest.raises(RuntimeError, match="Protected finalization fixture evidence prevents downgrade"):
        async with async_session_maker() as db, db.begin():
            await (await db.connection()).run_sync(inverse)
    assert await attempt.observe() == committed


@pytest.mark.parametrize("attempt", ["revoked", "expired"], indirect=True)
async def test_preexisting_revocation_or_expired_evidence_does_not_write(attempt, workspace):
    if attempt.mode == "revoked":
        tenant_id = workspace.tenants[0].id
        async with async_session_maker() as db:
            membership_id = await db.scalar(
                select(TenantUser.id).where(
                    TenantUser.tenant_id == tenant_id,
                    TenantUser.user_id == workspace.other_user.id,
                    TenantUser.channel == "web",
                )
            )
        assert membership_id is not None
        with workspace.scope():
            assert await TenantUserManager().disable_web_member(tenant_id=tenant_id, membership_id=membership_id)
        reason = "active originating fixture membership must be observed"
    else:
        reason = "stale, expired"
    async with attempt.target.login(FINALIZER) as db:
        with pytest.raises(FinalizationHeld, match=reason):
            await stage_fixture_finalization(db, attempt_id=attempt.id, synthetic_ciphertext=attempt.replacement)
    assert await attempt.observe() == (attempt.generation, None)
    async with async_session_maker() as db:
        assert (
            await db.scalar(
                select(_VAULT.c.id).where(
                    _VAULT.c.id == attempt.credential, _VAULT.c.secret_encrypted == attempt.original
                )
            )
            == attempt.credential
        )
