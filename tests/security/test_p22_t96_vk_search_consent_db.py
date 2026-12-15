"""Dormant C6 identity and lifecycle checks on a real disposable Alembic chain."""

import json
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import IntegrityError

from app.core.database import async_session_maker, engine
from app.core.pii import encrypt_pii
from app.models import Job, Source, UserCredential
from app.models.managers.user_credential_manager import user_credentials
from app.models.planner.execution_plan import TaskPlanBinding, TaskPlanRevision, VKSearchConsentDraft
from app.models.planner.task_run import TaskRun
from app.services.commands.task_deletion import task_deletion_service
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.social import vk_oauth
from app.services.task_execution_plans import execution_plan_service
from app.types import SourceType
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
_BASE = "0176"
_SCHEMA = "t96c6_drill"
_DECISIONS = VKSearchConsentDraft.__table__
_PERMISSIONS = (
    "model_types",
    "permissions",
    "roles",
    "role_permission",
    "workspace_roles",
    "workspace_role_permission",
)


def _permissions(db):
    return {
        table: sha256(
            "\n".join(db.scalars(text(f"SELECT to_jsonb(r)::text FROM {_SCHEMA}.{table} r ORDER BY 1"))).encode()
        ).hexdigest()
        for table in _PERMISSIONS
    }


def _head(db):
    return db.scalar(text(f"SELECT version_num FROM {_SCHEMA}.alembic_version"))


@pytest.fixture
async def target():
    assert require_isolated_schema() == _SCHEMA
    cfg = Config("alembic.ini", cmd_opts=Namespace(x=[]))
    script = ScriptDirectory.from_config(cfg)
    rev = script.get_revision(script.get_current_head())
    assert rev.path.endswith("_vk_search_consent.py") and rev.down_revision == _BASE
    async with async_session_maker() as db:
        assert await db.scalar(text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''"))
        assert await db.scalar(text(f"SELECT version_num FROM {_SCHEMA}.alembic_version")) == rev.revision
    return cfg, rev.revision


async def _login(user_id, lifetime=3600):
    await vk_oauth._store_vault_token(
        user_id=user_id,
        access_token="synthetic-access",
        refresh_token="synthetic-refresh",
        expires_in=lifetime,
        meta={"user_id": 91},
    )
    return await _credential(user_id)


async def _credential(user_id):
    async with async_session_maker() as db:
        return (
            await db.execute(
                select(UserCredential.id, UserCredential.vk_search_epoch, UserCredential.meta).filter_by(
                    user_id=user_id, platform="vk", kind="user_token"
                )
            )
        ).one()


async def test_real_consent_cycle_adds_no_legacy_authority_or_permissions(target, workspace):
    cfg, head = target
    with engine.begin() as db:
        cfg.attributes["connection"] = db
        before = _permissions(db)
        command.downgrade(cfg, _BASE)
        assert _head(db) == _BASE and _permissions(db) == before
        legacy = db.scalar(
            text(
                f"INSERT INTO {_SCHEMA}.user_credentials (user_id, platform, kind, secret_encrypted, meta) "
                "VALUES (:person, 'vk', 'user_token', 'synthetic-before-upgrade', '{}'::json) RETURNING id"
            ),
            {"person": workspace.user.id},
        )
        command.upgrade(cfg, head)
        assert _head(db) == head and _permissions(db) == before
        assert db.execute(select(UserCredential.vk_search_epoch).where(UserCredential.id == legacy)).one() == (None,)
        assert db.scalar(select(_DECISIONS.c.decision_id).limit(1)) is None


@pytest.mark.parametrize("outcome", ["rotated", "failed"])
async def test_renewal_failure_relogin_and_revoke_fence_existing_epoch(target, workspace, monkeypatch, outcome):
    person = workspace.user.id
    original = await _login(person, lifetime=-1)
    assert original.vk_search_epoch is not None
    async with async_session_maker() as db, db.begin():
        tg = await db.scalar(
            insert(UserCredential)
            .values(
                user_id=person,
                platform="telegram",
                kind="session",
                secret_encrypted="synthetic-opaque",
                meta={"synthetic": True},
            )
            .returning(UserCredential.id)
        )

    async def no_service_token(platform, *, kinds):
        assert (platform, kinds) == ("vk", ("service_token",))
        return None

    calls = 0

    async def respond(data):
        nonlocal calls
        calls += 1
        assert data["grant_type"] == "refresh_token" and data["client_id"] == "63"
        pending = await _credential(person)
        assert pending.id == original.id and pending.vk_search_epoch is None
        assert pending.meta["refresh_attempt"]["state"] == "pending"
        if outcome == "failed":
            raise ValueError("synthetic provider failure")
        return {"access_token": "synthetic-new-access", "refresh_token": "synthetic-new-refresh", "expires_in": 3600}

    monkeypatch.setattr(vk_oauth, "settings", SimpleNamespace(VK_APP_ID="63"))
    monkeypatch.setattr(vk_oauth, "resolve_token", no_service_token)
    monkeypatch.setattr(vk_oauth, "_post_form", respond)
    refreshed = await vk_oauth.refresh_user_token(person)
    final = await _credential(person)
    assert calls == 1 and final.id == original.id
    if outcome == "failed":
        assert refreshed is None and final.vk_search_epoch is None
    else:
        assert refreshed == "synthetic-new-access"
        assert final.vk_search_epoch is not None and final.vk_search_epoch != original.vk_search_epoch

    login = await _login(person)
    assert login.id == original.id and login.vk_search_epoch not in (
        None,
        original.vk_search_epoch,
        final.vk_search_epoch,
    )
    await user_credentials.update_by_id(login.id, is_active=False)
    assert (await _credential(person)).vk_search_epoch is None
    await user_credentials.update_by_id(login.id, is_active=True)
    assert (await _credential(person)).vk_search_epoch not in (None, login.vk_search_epoch, original.vk_search_epoch)
    async with async_session_maker() as db, db.begin():
        await db.execute(update(UserCredential).where(UserCredential.id == tg).values(label="unrelated write"))
        untouched = await db.get(UserCredential, tg)
        assert untouched.vk_search_epoch is None and untouched.meta == {"synthetic": True} and untouched.is_active
        assert await db.scalar(select(_DECISIONS.c.decision_id).limit(1)) is None


@pytest.fixture
async def decision(target, workspace, vk_sources):
    tenant = workspace.tenants[0].id
    personal = await _login(workspace.user.id)
    shared, foreign = vk_sources
    with workspace.scope():
        card = await task_service.create(CreateTask(title="Dormant synthetic consent"))
    async with async_session_maker() as db, db.begin():
        lane = Source(
            tenant_id=tenant,
            platform_id=(await db.get(Source, shared)).platform_id,
            name="Synthetic private VK SEARCH",
            external_id="draft-consent-fixture",
            source_type=SourceType.SEARCH,
            params={},
            owner_card_id=card.id,
            is_active=False,
        )
        db.add(lane)
        await db.flush()
        key = {"tenant_id": tenant, "task_id": card.id, "revision": 1}
        plan = {
            "steps": [{"name": "read", "operation": "social.cached", "bindings": ["vk"]}],
            "bindings": [
                {
                    "name": "vk",
                    "capability": "vk.posts.read",
                    "resource_id": lane.id,
                    "vk_access": {"mode": "user", "credential_id": personal.id},
                }
            ],
        }
        raw = json.dumps({"plan": plan, "methodology": {"scenarios": {}}})
        db.add(TaskPlanRevision(**key, definition_encrypted=encrypt_pii(raw)))
        await db.flush()
        db.add(TaskPlanBinding(**key, name="vk", kind="social_source", source_id=lane.id))
        now = datetime.now(timezone.utc)
        values = dict(
            key,
            decision_id=uuid4(),
            contract_version=1,
            binding_name="vk",
            source_id=lane.id,
            principal_id=workspace.user.id,
            reviewer_id=workspace.other_user.id,
            credential_id=personal.id,
            credential_epoch=personal.vk_search_epoch,
            definition_sha256=sha256(raw.encode()).hexdigest(),
            authority_sha256=sha256(b"synthetic authority metadata only").hexdigest(),
            evidence_sha256=sha256(b"synthetic unissued review").hexdigest(),
            decided_at=now,
            expires_at=now + timedelta(hours=1),
        )
    return values, foreign


async def test_draft_is_immutable_except_withdrawal_and_does_not_authorize_admission(target, workspace, decision):
    values, foreign = decision
    tenant, task, identity = values["tenant_id"], values["task_id"], values["decision_id"]
    async with async_session_maker() as db, db.begin():
        invalid = (
            {"tenant_id": workspace.tenants[1].id},
            {"revision": 2},
            {"source_id": foreign},
            {"principal_id": workspace.other_user.id},
            {"credential_epoch": uuid4()},
        )
        for mismatch in invalid:
            with pytest.raises(IntegrityError, match="VK search decision"):
                async with db.begin_nested():
                    await db.execute(insert(_DECISIONS).values(values | mismatch))
        await db.execute(insert(_DECISIONS).values(values))
    with workspace.scope(), pytest.raises(ExecutionPlanError, match="resource_unavailable"):
        await execution_plan_service.load_for_admission(task, 1)

    cfg, head = target
    with engine.begin() as db:
        cfg.attributes["connection"] = db
        before = _permissions(db)
        with pytest.raises(RuntimeError, match="decision metadata prevents downgrade"), db.begin_nested():
            command.downgrade(cfg, _BASE)
        assert _head(db) == head and _permissions(db) == before

    async with async_session_maker() as db, db.begin():
        row = update(_DECISIONS).where(_DECISIONS.c.tenant_id == tenant, _DECISIONS.c.decision_id == identity)
        with pytest.raises(IntegrityError, match="one-way withdrawal"):
            async with db.begin_nested():
                await db.execute(row.values(evidence_sha256="b" * 64))
        await db.execute(row.values(withdrawn_at=datetime.now(timezone.utc)))
        with pytest.raises(IntegrityError, match="one-way withdrawal"):
            async with db.begin_nested():
                await db.execute(row.values(withdrawn_at=None))
        assert not await db.scalar(select(Job.id).filter_by(tenant_id=tenant).limit(1))
        assert not await db.scalar(select(TaskRun.id).filter_by(tenant_id=tenant).limit(1))

    # The dormant metadata must not turn into a permanent deletion dependency.
    with workspace.scope():
        preview = await task_deletion_service.preview(task, scope="occurrence")
        await task_deletion_service.confirm(task, scope="occurrence", confirmation=preview.confirmation)
    async with async_session_maker() as db:
        assert await db.scalar(select(_DECISIONS.c.decision_id).where(_DECISIONS.c.decision_id == identity)) is None
        lane = await db.get(Source, values["source_id"])
        assert lane.lane_private and not lane.is_active and lane.owner_card_id is None


async def test_revocation_keeps_draft_identity_but_vault_deletion_does_not_block(target, decision):
    values, _ = decision
    credential, identity = values["credential_id"], values["decision_id"]
    async with async_session_maker() as db, db.begin():
        await db.execute(insert(_DECISIONS).values(values))
    await user_credentials.update_by_id(credential, is_active=False)
    async with async_session_maker() as db, db.begin():
        snapshot = (await db.execute(select(_DECISIONS).where(_DECISIONS.c.decision_id == identity))).one()
        assert snapshot.credential_epoch == values["credential_epoch"]
        assert await db.scalar(select(UserCredential.vk_search_epoch).where(UserCredential.id == credential)) is None
        with pytest.raises(IntegrityError, match="credential epoch does not match"):
            async with db.begin_nested():
                await db.execute(insert(_DECISIONS).values(values | {"decision_id": uuid4()}))
    await user_credentials.update_by_id(credential, is_active=True)
    async with async_session_maker() as db, db.begin():
        current = await db.scalar(select(UserCredential.vk_search_epoch).where(UserCredential.id == credential))
        assert current is not None and current != values["credential_epoch"]
        with pytest.raises(IntegrityError, match="credential epoch does not match"):
            async with db.begin_nested():
                await db.execute(insert(_DECISIONS).values(values | {"decision_id": uuid4()}))
        await db.execute(delete(UserCredential).where(UserCredential.id == credential))
        assert await db.scalar(select(_DECISIONS.c.decision_id).where(_DECISIONS.c.decision_id == identity)) is None
