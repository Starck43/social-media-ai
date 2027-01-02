"""Serialized test_schema: author, publish, reopen, dispatch, inspect and confirm once."""

import json
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.google_drive import connection
from app.jobs.dispatcher import _execute_claimed
from app.models import ConnectorProvider, PlatformRole, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskEffectReceipt
from app.services.file_workspace.disk_create import DiskCreateRequest
from app.services.file_workspace.drive_tasks import inspect_drive
from app.services.file_workspace.queued_actions import disk_create
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_source_eligibility import disk_choices
from app.services.workspace.task_results_view import task_results_payload
from app.web.task_editor import _decode_editor_plan, editor_plan
from tests.shared.drive_task_transport import mount_drive

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_drive_job_and_one_shot_receipt(workspace, monkeypatch):
    provider = mount_drive(monkeypatch, SimpleNamespace())
    monkeypatch.setattr(settings, "GOOGLE_DRIVE_CLIENT_ID", "task-fixture")
    monkeypatch.setattr(settings, "GOOGLE_DRIVE_CLIENT_SECRET", SecretStr("fixture"))
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://fixture.test")
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    actor = workspace.user
    tenant = workspace.tenants[0]
    scope = connection._GRANT_SCOPES["read_write"]
    async with async_session_maker() as session, session.begin():
        # Do not alter global visibility or any pre-existing user. Drive defaults to superuser-only.
        catalog = await session.get(ConnectorProvider, "google_drive")
        assert catalog is not None, "test_schema must include the T45 provider"
        if catalog.superuser_only:
            session.add(actor)
            actor.role = await session.scalar(select(PlatformRole).where(PlatformRole.codename == "superuser"))
            assert actor.role
        row = WorkspaceConnection(
            tenant_id=tenant.id,
            owner_user_id=actor.id,
            provider_id="google_drive",
            platform="google_drive",
            auth_method="oauth2",
            account_key="my_drive",
            schema_version=CATALOG_VERSION,
            is_active=True,
            state="verified",
            label="Google Drive",
            config={
                "root_id": "home",
                "grant_revision": "a" * 32,
                "drive_scope": scope,
                "selected_folders": [{"id": "chosen", "name": "Reports", "access": "read_write"}],
            },
        )
        session.add(row)
        await session.flush()
        secret = WorkspaceConnectionSecret(connection_id=row.id)
        connection._store(secret, "synthetic", "fixture", 600, "task-fixture", scope)
        session.add(secret)
    identity = (tenant.id, actor.id, "owner")
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic Drive task"))
        async with async_session_maker() as session, session.begin():
            choices, _ = await disk_choices(session, identity)
            (only,) = choices
            form = {"task_type": "documents", "disk_key": only["disk_key"], "disk_limit": "3"}
            plan, _ = await editor_plan(session, identity, form, task_id=task.id)
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(plan), require_runnable=True)
        async with async_session_maker() as session:
            persisted = await task_service._task(session, task.id, identity)
            current = await execution_plan_service._revision(session, persisted)
            assert _decode_editor_plan(current)["disk_key"] == only["disk_key"]
        run = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="drive-test")
    job = await JobManager.claim_job(run.job_id)
    assert (await _execute_claimed(job))["status"] == "done"
    assert provider.calls and all(call.method == "GET" and "alt" not in call.url.params for call in provider.calls)
    with workspace.scope():
        result = await task_results_payload(task.id, run_id=run.run_id)
        (folder,) = result["drive_reviews"]
        assert folder["count"] == 1
        binding = folder["binding"]
        listed = await inspect_drive(task.id, run.run_id, binding)
        assert listed["files"] == [{"index": 0, "name": "file.txt", "size": 5}]
        assert (await inspect_drive(task.id, run.run_id, binding, 0))["document"]["text"] == "hello"
        draft = DiskCreateRequest(task.id, run.run_id, row.id, "new.txt", "new text", binding)
        preview = await disk_create.preview(draft)
        confirmation = dict(confirmation=preview["confirmation"], approved=True)
        assert await disk_create.confirm(draft, **confirmation) == "created"
        with pytest.raises(PermissionError, match="already_claimed"):
            await disk_create.confirm(draft, **confirmation)
        assert await disk_create.reconcile(draft) == "created"
        assert sum(req.method == "POST" for req in provider.calls) == 1
        async with async_session_maker() as session, session.begin():
            receipt = await session.scalar(select(TaskEffectReceipt).filter_by(run_id=run.run_id))
            assert receipt.state == "settled"
            revoked = await session.get(WorkspaceConnection, row.id)
            revoked.is_active = False
        count = len(provider.calls)
        with pytest.raises(PermissionError):
            await inspect_drive(task.id, run.run_id, binding, 0)
        assert count == len(provider.calls)
