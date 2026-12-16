"""Disposable PostgreSQL role/commit rehearsal; synthetic only."""

import asyncio
import json
import os
import stat
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import pytest
from cryptography.fernet import Fernet
from sqlalchemy.engine import make_url

from app.core.config import settings
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
_ACTORS = ("finalizer", "issuer", "reviewer", "worker")
_ROLES = tuple(f"t105_proof_{a}" for a in ("keeper", *_ACTORS))
_INSTALL = Path(__file__).with_name("t105_finalization_fixture") / "contract.sql"
_ADVANCE = "SELECT t105_proof.advance($1, $2::jsonb, $3, $4)"
_READ = "SELECT * FROM t105_proof.records WHERE id = $1"
_OWNER_SCHEMA_ACL = """
SELECT nspacl::text FROM pg_namespace
WHERE nspname = 't12_drill'
  AND nspowner = (SELECT oid FROM pg_roles WHERE rolname = session_user)
  AND nspacl IS NOT NULL AND nspacl = acldefault('n', nspowner)
"""
_FRESH_PROCESS = """
import asyncio, json, sys
from uuid import UUID
import asyncpg

async def main():
    socket, port, id, pin, generation = json.load(sys.stdin)
    conn = await asyncpg.connect(host=socket, port=port, user="t105_proof_worker", database="t105_proof", timeout=5)
    try:
        result = await conn.fetchval(
            "SELECT t105_proof.advance($1, $2::jsonb, $3, 'consume')",
            UUID(id), pin, UUID(generation),
        )
        print(json.dumps(result))
    finally:
        await conn.close()

asyncio.run(main())
"""


@dataclass(frozen=True)
class Target:
    root: Path
    socket: Path
    port: int
    admin: str

    @asynccontextmanager
    async def connect(self, actor=None):
        if actor is not None and actor not in _ACTORS:
            raise ValueError("unknown fixture role")
        role = self.admin if actor is None else f"t105_proof_{actor}"
        conn = await asyncpg.connect(host=str(self.socket), port=self.port, database="t105_proof", user=role, timeout=5)
        try:
            location = await conn.fetchrow(
                """
                SELECT current_database() AS db, session_user::text AS role,
                    inet_server_addr() IS NULL AND current_setting('listen_addresses') = '' AS unix_only
                """
            )
            assert tuple(location.values()) == ("t105_proof", role, True)
            yield conn
        finally:
            await conn.close()


@pytest.fixture
async def target():
    root_setting = os.environ.get("T105_PG_PROOF_ROOT")
    if not root_setting:
        pytest.skip("isolated T105 fixture not requested")
    assert Path(root_setting).is_absolute()
    root = Path(root_setting).resolve(strict=True)
    assert root.name.startswith("t105-proof-")
    socket = (root / "socket").resolve(strict=True)
    assert socket.parent == root
    for path in (root, socket, root / "data"):
        info = path.stat()
        assert info.st_uid == os.getuid() and stat.S_ISDIR(info.st_mode) and not (info.st_mode & 0o077)
    url = make_url(settings.POSTGRES_URL)
    assert require_isolated_schema() == "t12_drill"
    assert url.database == "t105_proof" and url.host is None and url.query["host"] == str(socket)
    assert url.password is None and url.username and url.username not in _ROLES
    target = Target(root, socket, int(url.query["port"]), url.username)
    assert stat.S_ISSOCK((socket / f".s.PGSQL.{target.port}").stat().st_mode)
    async with target.connect() as db:
        assert Path(await db.fetchval("SHOW data_directory")).resolve() == root / "data"
        assert (await db.fetchval("SHOW unix_socket_directories")) == str(socket)
        assert await db.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = session_user")
        assert not await db.fetchval("SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = ANY($1::text[]))", _ROLES)
        assert await db.fetchval("SELECT to_regnamespace('t105_proof')") is None
        # A temporary schema GRANT/REVOKE materializes a NULL ACL. Require an
        # explicit owner-only fixture baseline before any fixture DDL.
        original_acl = await db.fetchval(_OWNER_SCHEMA_ACL)
        assert original_acl is not None, "provision an explicit owner-only t12_drill ACL before the snapshot"
        async with db.transaction():
            await db.execute(_INSTALL.read_text())
    try:
        yield target
    finally:
        async with target.connect() as db, db.transaction():
            await db.execute(
                """
                DROP SCHEMA t105_proof CASCADE;
                REVOKE UPDATE (is_active), SELECT (tenant_id, user_id, is_active)
                    ON t12_drill.tenant_users FROM t105_proof_keeper;
                REVOKE UPDATE (secret_encrypted), SELECT (id, user_id, platform, kind, is_active, vk_search_generation)
                    ON t12_drill.user_credentials FROM t105_proof_keeper;
                REVOKE USAGE ON SCHEMA t12_drill FROM t105_proof_keeper;
                DROP ROLE t105_proof_finalizer, t105_proof_issuer, t105_proof_reviewer,
                    t105_proof_worker, t105_proof_keeper;
                """
            )
            assert not await db.fetchval("SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = ANY($1::text[]))", _ROLES)
            assert await db.fetchval("SELECT to_regnamespace('t105_proof')") is None
            assert await db.fetchval(_OWNER_SCHEMA_ACL) == original_acl, "raw t12_drill schema ACL changed"


@dataclass(frozen=True, repr=False)
class Contract:
    target: Target
    id: UUID
    pin: dict
    cipher: str

    async def facts(self):
        async with self.target.connect() as db:
            return await db.fetchrow(_READ, self.id)

    async def generation(self):
        async with self.target.connect() as db:
            return await db.fetchval(
                "SELECT vk_search_generation FROM t12_drill.user_credentials WHERE id = $1",
                self.pin["credential_id"],
            )

    async def finalize(self, db=None):
        if db is None:
            async with self.target.connect("finalizer") as conn:
                return await self.finalize(conn)
        return await db.fetchval("SELECT t105_proof.finalize($1, $2)", self.id, self.cipher)

    async def step(self, actor, step, generation, *, db=None, pin=None, id=None):
        if db is None:
            async with self.target.connect(actor) as conn:
                return await self.step(actor, step, generation, db=conn, pin=pin, id=id)
        return await db.fetchval(
            _ADVANCE, id or self.id, json.dumps(self.pin if pin is None else pin), generation, step
        )

    async def ready(self):
        assert await self.finalize()
        generation = await self.generation()
        assert not await self.step("reviewer", "review", generation)
        assert not await self.step("worker", "consume", generation)
        assert await self.step("issuer", "issue", generation)
        assert not await self.step("worker", "consume", generation)
        assert await self.step("reviewer", "review", generation)
        return generation

    async def fresh_worker(self, generation):
        payload = [str(self.target.socket), self.target.port, str(self.id), json.dumps(self.pin), str(generation)]
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-c",
            _FRESH_PROCESS,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(json.dumps(payload).encode()), timeout=12)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        assert proc.returncode == 0, stderr.decode()
        return json.loads(stdout)


@pytest.fixture
async def contract(target, workspace):
    owner = workspace.user.id
    tenant = workspace.tenants[0].id
    key = Fernet(Fernet.generate_key())
    new = key.encrypt(b"synthetic-finalized-placeholder").decode()
    async with target.connect() as db, db.transaction():
        credential = await db.fetchval(
            """
            INSERT INTO t12_drill.user_credentials (platform, kind, user_id, secret_encrypted, meta)
            VALUES ('vk', 'user_token', $1, $2, '{}') RETURNING id
            """,
            owner,
            key.encrypt(b"synthetic-before-placeholder").decode(),
        )
        assert await db.fetchval(
            "SELECT EXISTS (SELECT FROM t12_drill.tenant_users WHERE tenant_id = $1 AND user_id = $2 AND is_active)",
            tenant,
            owner,
        )
        pin = {
            "tenant_id": tenant,
            "owner_id": owner,
            "credential_id": credential,
            "subject": 42002,
            "app": "42001",
            "method": "newsfeed.search",
            "policy_revision": str(uuid4()),
            "effective_scopes": ["fixture.scope"],
            "required_scopes": ["fixture.scope"],
        }
        id = uuid4()
        await db.execute(
            """
            INSERT INTO t105_proof.records (id, tenant_id, owner_id, credential_id, pin, expires_at)
            VALUES ($1, $2, $3, $4, $5::jsonb, clock_timestamp() + interval '5 minutes')
            """,
            id,
            tenant,
            owner,
            credential,
            json.dumps(pin),
        )
    try:
        yield Contract(target, id, pin, new)
    finally:
        async with target.connect() as db, db.transaction():
            await db.execute("DELETE FROM t105_proof.records WHERE id = $1", id)
            await db.execute("DELETE FROM t12_drill.user_credentials WHERE id = $1", credential)
            assert not await db.fetchval(
                "SELECT EXISTS (SELECT FROM t12_drill.user_credentials WHERE id = $1)", credential
            )


async def test_atomic_vault_write_and_fact_not_visible_until_commit(contract):
    original = await contract.generation()
    assert original is not None
    assert not await contract.step("issuer", "issue", original, id=uuid4())
    assert not await contract.step("issuer", "issue", original)
    async with contract.target.connect("finalizer") as db:
        tx = db.transaction()
        await tx.start()
        assert await contract.finalize(db)
        assert await contract.generation() == original
        assert (await contract.facts())["finalized_at"] is None
        await tx.rollback()
    assert await contract.generation() == original
    assert (await contract.facts())["generation"] is None
    assert await contract.finalize()
    current = await contract.generation()
    assert current != original
    assert (await contract.facts())["generation"] == current
    assert not await contract.finalize()
    wrong_pin = dict(contract.pin, tenant_id=contract.pin["tenant_id"] + 1)
    assert not await contract.step("issuer", "issue", current, pin=wrong_pin)
    assert not await contract.step("issuer", "issue", original)
    assert await contract.step("issuer", "issue", current)


@pytest.mark.parametrize("actor", ["issuer", "reviewer", "worker"])
async def test_distinct_roles_cannot_finalize_or_write_the_private_fact_directly(contract, actor):
    assert await contract.finalize()
    async with contract.target.connect(actor) as db:
        rights = await db.fetchrow(
            """
            SELECT rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, rolreplication,
                EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid) AS has_parent
            FROM pg_roles AS r WHERE rolname = session_user
            """
        )
        assert not any(rights.values())
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await contract.finalize(db)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await db.execute("UPDATE t105_proof.records SET reviewed_at = clock_timestamp() WHERE id = $1", contract.id)
    generation = await contract.generation()
    wrong_stage = {"issuer": "review", "reviewer": "issue", "worker": "issue"}[actor]
    assert not await contract.step(actor, wrong_stage, generation)


async def test_only_one_committed_use_across_connections_and_a_fresh_process(contract):
    generation = await contract.ready()
    async with contract.target.connect("worker") as worker:
        tx = worker.transaction()
        await tx.start()
        assert await contract.step("worker", "consume", generation, db=worker)
        assert (await contract.facts())["used_at"] is None
        await tx.rollback()
    assert (await contract.facts())["used_at"] is None
    results = await asyncio.wait_for(
        asyncio.gather(*(contract.step("worker", "consume", generation) for _ in range(2))), timeout=8
    )
    assert sorted(results) == [False, True]
    snapshot = await contract.facts()
    assert snapshot["used_at"] is not None
    assert await contract.fresh_worker(generation) is False
    assert await contract.facts() == snapshot


@pytest.mark.parametrize("change", ["revoked", "rotated", "membership", "expired"])
async def test_review_does_not_survive_a_changed_current_state(contract, change):
    generation = await contract.ready()
    if change == "revoked":
        assert await contract.step("reviewer", "revoke", generation)
    else:
        async with contract.target.connect() as db:
            if change == "rotated":
                await db.execute(
                    "UPDATE t12_drill.user_credentials SET label = 'ordinary synthetic edit' WHERE id = $1",
                    contract.pin["credential_id"],
                )
                assert await contract.generation() != generation
            elif change == "membership":
                await db.execute(
                    "UPDATE t12_drill.tenant_users SET is_active = false WHERE tenant_id = $1 AND user_id = $2",
                    contract.pin["tenant_id"],
                    contract.pin["owner_id"],
                )
            else:
                await db.execute(
                    "UPDATE t105_proof.records SET expires_at = clock_timestamp() WHERE id = $1",
                    contract.id,
                )
    assert await contract.fresh_worker(generation) is False
    assert (await contract.facts())["used_at"] is None
