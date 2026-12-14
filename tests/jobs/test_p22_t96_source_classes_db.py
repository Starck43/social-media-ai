"""T96.C2 Variant A: only metadata and revision checks, never execute a provider."""

import json
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.catalog.task_capabilities import Direction
from app.integrations.task_resource_pins import WorkspaceAccountPin
from app.integrations.task_resources import ResolutionIssue, resolve_task_resource
from app.models import (
    Job,
    PersonalConnectorAuthorization,
    Platform,
    Source,
    WorkspaceAuthorizationGrant,
    WorkspaceConnection,
    WorkspaceConnectionSecret,
)
from app.models.planner import TaskPlanRevision, TaskRun, TaskTrigger
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service as plans
from app.services.task_run_correspondence import account_scope
from app.types import PlatformType, SourceType
from scripts.rehearse_task_fence import _check_target
from tests.jobs.test_p22_t03_execution_plan_db import _connection
from tests.jobs.test_p22_t28_disk_folder_db import _disk_connection, _disk_plan_payload
from tests.shared.execution_plan_payloads import mail_plan
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
async def disposable():
    # Autouse so the target guard precedes even the workspace fixture's inserts.
    if require_isolated_schema() != "t12_drill":
        pytest.skip("requires private T96 t12_drill")
    async with async_session_maker() as db:
        await _check_target(db)
        assert (await db.scalars(text("SELECT version_num FROM t12_drill.alembic_version"))).all() == ["0176"]


def _social(source_id, *, grant_id=None):
    binding = (
        {"capability": "vk.posts.read", "vk_access": {"mode": "api"}}
        if grant_id is None
        else {"capability": "telegram.session.read", "telegram_grant": [grant_id, 1]}
    )
    return {
        "steps": [{"name": "read", "operation": "social.cached", "bindings": ["source"]}],
        "bindings": [{"name": "source", "resource_id": source_id, **binding}],
    }


def _correspondence(connection_id):
    return {
        "steps": [
            {
                "name": "read",
                "operation": "messages.read_connected",
                "account_scope": "selected",
                "connection_ids": [connection_id],
            }
        ]
    }


async def _deny_publication(task, version, raw, reason="resource_unavailable"):
    with pytest.raises(ExecutionPlanError, match=f"^{reason}$"):
        await plans.preview(task.id, raw)
    with pytest.raises(ExecutionPlanError, match=f"^{reason}$"):
        await plans.publish(task.id, version, raw)


async def _exercise(workspace, payload, resource_id):
    raw = json.dumps(payload)
    tenant = workspace.tenants[0].id
    # Same actor has owner rights in both tenants. A foreign task must not be
    # able to import even an otherwise valid resource and its exact pin.
    with workspace.scope(1):
        foreign = await task_service.create(CreateTask(title="Foreign control"))
        await _deny_publication(foreign, foreign.version, raw)
        assert await plans.get_reference(foreign.id) is None

    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic source control"))
        preview = await plans.preview(task.id, raw)
        assert preview["runnable"] and preview["operations"] == [s["operation"] for s in payload["steps"]]
        saved = await plans.publish(task.id, task.version, raw, require_runnable=True)
        allowed = await plans.load_for_admission(task.id, saved.revision)
        assert allowed.reference == saved
        operation = allowed.plan.steps[0].operation
        async with async_session_maker() as db, db.begin():
            if operation == "messages.read_connected":
                # Correspondence is not a social Source or folder binding.
                accounts = await account_scope(db, tenant, workspace.user.id, allowed.plan.steps[0])
                assert [(a["id"], bool(a.get("history_pin"))) for a in accounts] == [(resource_id, True)]
                conn = await db.get(WorkspaceConnection, resource_id)
                conn.config = {"history_intake": {**conn.config["history_intake"], "active": False}}
            else:
                assert [(r.tenant_id, r.actor_id, r.selection.resource_id) for r in allowed.resources] == [
                    (tenant, workspace.user.id, resource_id)
                ]
                if operation == "social.cached":
                    # One-way classification under the real 0176 guard. Even
                    # the original card gains no private read authority.
                    (await db.get(Source, resource_id)).owner_card_id = task.id
                else:
                    assert operation in {"disk.list_folder", "mail.read_headers"}
                    (await db.get(WorkspaceConnection, resource_id)).is_active = False

        await _deny_publication(task, saved.task_version, raw)
        with pytest.raises(ExecutionPlanError, match="^resource_unavailable$"):
            await plans.load_for_admission(task.id, saved.revision)
        assert await plans.get_reference(task.id) == saved
        async with async_session_maker() as db:
            if operation == "social.cached":
                lane = await db.get(Source, resource_id)
                assert lane.owner_card_id == task.id and lane.lane_private and not lane.is_active
                assert not await db.scalar(
                    select(Source.id).where(Source.id == resource_id, Source.available_for_task_binding(tenant))
                )
            for model in (TaskRun, TaskTrigger, Job):
                assert not await db.scalar(select(model).filter_by(tenant_id=tenant).limit(1))


async def test_vk_shared_then_private(workspace, vk_sources):
    own, _ = vk_sources
    await _exercise(workspace, _social(own), own)


async def test_telegram_shared_then_private(workspace, monkeypatch):
    # Exercise the metadata resolver only. No session material or transport.
    monkeypatch.setattr(settings, "TELEGRAM_ACCOUNT_RUNTIME_ENABLED", True)
    tenant, actor = workspace.tenants[0].id, workspace.user.id
    async with async_session_maker() as db, db.begin():
        platform = await db.scalar(select(Platform.id).filter_by(platform_type=PlatformType.TELEGRAM, is_active=True))
        assert platform is not None
        account = PersonalConnectorAuthorization(
            owner_user_id=actor,
            provider_id="telegram",
            auth_method="mtproto",
            subject_key="90014",
            revision=1,
            state="active",
            secret_encrypted="synthetic-unreadable-not-a-session",
        )
        db.add(account)
        await db.flush()
        grant = WorkspaceAuthorizationGrant(
            tenant_id=tenant, owner_user_id=actor, authorization_id=account.id, authorization_revision=1
        )
        db.add(grant)
        await db.flush()
        source = Source(
            tenant_id=tenant,
            platform_id=platform,
            owner_user_id=actor,
            name="Synthetic channel",
            external_id="synthetic-" + uuid4().hex,
            source_type=SourceType.CHANNEL,
            is_active=True,
            params={"mode": "user", "telegram_authorization": {"grant_id": grant.id, "authorization_revision": 1}},
        )
        db.add(source)
        await db.flush()
    await _exercise(workspace, _social(source.id, grant_id=grant.id), source.id)


async def test_documents_folder_revoked(workspace, monkeypatch):
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    cid, pin = await _disk_connection(workspace, provider="yandex_disk")
    binding = {
        "name": "docs",
        "capability": "yandex_disk.folders.list",
        "resource_id": cid,
        "path": "/work",
        "workspace_account": pin,
    }
    await _exercise(workspace, _disk_plan_payload([binding]), cid)


async def test_mail_folder_revoked(workspace):
    cid, pin = await _connection(workspace)
    await _exercise(workspace, mail_plan(cid, pin), cid)


async def test_selected_correspondence_consent_revoked(workspace):
    key = f"{uuid4().hex}@example.invalid"
    consent = {
        "grant_id": str(uuid4()),
        "owner_user_id": workspace.user.id,
        "account_key": key,
        "active": True,
        "chat_id": -91,
    }
    async with async_session_maker() as db, db.begin():
        row = WorkspaceConnection(
            tenant_id=workspace.tenants[0].id,
            owner_user_id=workspace.user.id,
            platform="telegram",
            provider_id="telegram",
            auth_method="bot_token",
            schema_version=CATALOG_VERSION,
            label="Synthetic journal",
            account_key=key,
            config={"history_intake": consent},
            is_active=True,
            state="verified",
        )
        db.add(row)
        await db.flush()
    await _exercise(workspace, _correspondence(row.id), row.id)


async def test_generic_source_and_unknown_capability_cannot_reuse_a_known_route(workspace):
    cid, pin = await _connection(workspace)
    payload = mail_plan(cid, pin)
    raw = json.dumps(payload)
    unknown = "generic.unknown.read"
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Unknown control"))
        assert (await plans.preview(task.id, raw))["runnable"]
        selection = parse_execution_plan(raw).bindings[0].selection()
        async with async_session_maker() as db:
            refusal = await resolve_task_resource(
                db,
                tenant_id=workspace.tenants[0].id,
                actor_id=workspace.user.id,
                direction=Direction.READ,
                capability_id=unknown,
                selection=selection,
            )
            assert refusal == ResolutionIssue.UNSUPPORTED
        payload["bindings"][0]["capability"] = unknown
        await _deny_publication(task, task.version, json.dumps(payload), reason="invalid_execution_plan")
        # Even a verified row with a correctly pinned identity, a matching
        # folder and a nonempty envelope is not a supported provider.
        async with async_session_maker() as db, db.begin():
            generic = WorkspaceConnection(
                tenant_id=workspace.tenants[0].id,
                owner_user_id=workspace.user.id,
                platform="generic",
                provider_id="synthetic_generic",
                auth_method="app_password",
                schema_version=CATALOG_VERSION,
                label="Synthetic generic",
                account_key="generic@example.invalid",
                config={"imap_folders": ["INBOX"]},
                is_active=True,
                state="verified",
            )
            db.add(generic)
            await db.flush()
            db.add(WorkspaceConnectionSecret(connection_id=generic.id, secret_encrypted="synthetic-fixture"))
            generic_pin = WorkspaceAccountPin.from_connection(generic).digest
        for attempt in (mail_plan(generic.id, generic_pin), _correspondence(generic.id)):
            await _deny_publication(task, task.version, json.dumps(attempt))
        assert await plans.get_reference(task.id) is None
        async with async_session_maker() as db:
            assert not await db.scalar(select(TaskPlanRevision).filter_by(task_id=task.id))
