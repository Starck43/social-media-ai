"""Real canonical manual run, folder grant, concurrent approvals and crash recovery."""

import asyncio
import json
from dataclasses import replace
from hashlib import sha256

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.dispatcher import _execute_claimed
from app.models import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.job_manager import JobManager
from app.models.managers.yandex_disk_grant import make_grant
from app.models.planner import TaskEffectReceipt
from app.services.file_workspace import disk_create as create_module
from app.services.file_workspace.connections import create_yandex_connections
from app.services.file_workspace.disk_create import DiskCreateRequest
from app.services.file_workspace.queued_actions import disk_create
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


class Provider:
    def __init__(self):
        self.folder_id = "folder-id"
        self.revision = 10
        self.outcome = "created"
        self.verified = False
        self.puts = 0
        self.tickets = 0

    async def folder(self, token, root):
        assert (token, root) == ("write", "disk:/chosen")
        return self.folder_id, self.revision

    async def create(self, token, path, payload, *, before_put):
        assert (token, path, payload) == ("write", "disk:/chosen/one.txt", b"example")
        self.tickets += 1
        if self.outcome == "drift":
            self.revision += 1
        await before_put()
        self.puts += 1
        if self.outcome == "crash":
            raise RuntimeError("lost response")
        return self.outcome

    async def matches(self, token, path, payload):
        assert (token, path, payload) == ("write", "disk:/chosen/one.txt", b"example")
        return self.verified


@pytest.fixture
async def proposal(workspace, vk_sources, monkeypatch):
    provider = Provider()
    monkeypatch.setattr(disk_create, "_client", provider)
    monkeypatch.setattr(create_module, "DISK_CREATE_ENABLED", True)
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    for kind in ("", "WRITE_"):
        monkeypatch.setattr(settings, f"YANDEX_DISK_{kind}CLIENT_ID", "writer" if kind else "reader")
        monkeypatch.setattr(settings, f"YANDEX_DISK_{kind}CLIENT_SECRET", SecretStr("fixture"))
    plan = {
        "bindings": [
            {
                "name": "cached",
                "capability": "vk.posts.read",
                "resource_id": vk_sources[0],
                "vk_access": {"mode": "api"},
            }
        ],
        "steps": [{"name": "one", "operation": "social.cached", "bindings": ["cached"], "max_items": 5}],
    }
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic create"))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(plan), require_runnable=True)
        run = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="create")
        [mount] = await create_yandex_connections(
            tenant_id=workspace.tenants[0].id,
            actor_id=workspace.user.id,
            folders=[("/chosen", "read_write")],
            oauth_token="read",
            disk_grant=make_grant(dict(access_token="read", expires_in=600), "reader"),
            write_grant=make_grant(dict(access_token="write", expires_in=600), "writer", write=True),
        )
    job = await JobManager.claim_job(run.job_id)
    assert (await _execute_claimed(job))["status"] == "done"
    request = DiskCreateRequest(task.id, run.run_id, mount["id"], "one.txt", "example")
    with workspace.scope():
        preview = await disk_create.preview(request)
        assert preview["target"] == "disk:/chosen/one.txt" and preview["folder_revision"] == 10
        assert preview["operation"] == "yandex_disk.create" and preview["overwrite"] is False
        assert preview["scope"] == "selected_folder_only" and preview["oauth_scope"] == "whole_disk_read_write"
        assert preview["revision"] == run.revision and preview["sha256"] == sha256(b"example").hexdigest()
        assert "example" not in repr(preview) and provider.tickets == 0
    return request, dict(approved=True, confirmation=preview["confirmation"]), provider


async def _receipts(request):
    async with async_session_maker() as session:
        return list(await session.scalars(select(TaskEffectReceipt).filter_by(run_id=request.run_id)))


async def test_approval_race_is_durable_and_single_use(workspace, proposal):
    request, confirmation, provider = proposal
    with workspace.scope():
        results = await asyncio.gather(
            *(disk_create.confirm(request, **confirmation) for _ in range(2)), return_exceptions=True
        )
        assert "created" in results and sum(isinstance(result, PermissionError) for result in results) == 1, results
        assert await disk_create.reconcile(request) == "created"
    [row] = await _receipts(request)
    assert row.state == "settled" and row.started_at <= row.settled_at
    assert provider.tickets == provider.puts == 1


@pytest.mark.parametrize("outcome", ["pending", "unknown", "conflict", "crash"])
async def test_reconciliation_is_bound_and_never_reissues_ticket(workspace, proposal, outcome):
    request, confirmation, provider = proposal
    provider.outcome = outcome
    with workspace.scope():
        if outcome == "crash":
            with pytest.raises(RuntimeError, match="lost response"):
                await disk_create.confirm(request, **confirmation)
        else:
            assert await disk_create.confirm(request, **confirmation) == outcome
        with pytest.raises(PermissionError, match="already_claimed"):
            await disk_create.confirm(request, **confirmation)
        with pytest.raises(PermissionError, match="receipt_mismatch"):
            await disk_create.reconcile(replace(request, text="other"))
        provider.revision += 1
        assert await disk_create.reconcile(request) == ("conflict" if outcome == "conflict" else "unknown")
        provider.verified = True
        assert await disk_create.reconcile(request) == ("conflict" if outcome == "conflict" else "content_verified")
        fresh = await disk_create.preview(request)
        with pytest.raises(PermissionError, match="already_claimed"):
            await disk_create.confirm(request, approved=True, confirmation=fresh["confirmation"])
    assert provider.tickets == provider.puts == 1


@pytest.mark.parametrize("change", ["declined", "bytes", "path", "grant", "access", "folder", "after_ticket"])
async def test_revocation_and_approval_drift_prevent_dispatch(workspace, proposal, change):
    request, confirmation, provider = proposal
    if change == "declined":
        confirmation["approved"] = False
    if change == "bytes":
        request = replace(request, text="other")
    if change == "path":
        request = replace(request, name="two.txt")
    if change == "folder":
        provider.revision += 1
    if change == "after_ticket":
        provider.outcome = "drift"
    if change in {"grant", "access"}:
        async with async_session_maker() as session, session.begin():
            if change == "grant":
                secret = await session.get(WorkspaceConnectionSecret, request.connection_id)
                secret.secret_encrypted = ""
            else:
                row = await session.get(WorkspaceConnection, request.connection_id)
                policy = {**row.config["file_policy"]}
                del policy["write_consent"]
                row.config = {"file_policy": policy}
    with workspace.scope(), pytest.raises(PermissionError):
        await disk_create.confirm(request, **confirmation)
    assert provider.puts == 0 and provider.tickets == int(change == "after_ticket")
    assert len(await _receipts(request)) == int(change == "after_ticket")


async def test_replaced_folder_cannot_bypass_unknown_destination_hold(workspace, proposal):
    request, confirmation, provider = proposal
    provider.outcome = "unknown"
    with workspace.scope():
        assert await disk_create.confirm(request, **confirmation) == "unknown"
        provider.folder_id = "replacement-id"
        provider.verified = True
        with pytest.raises(PermissionError, match="receipt_mismatch"):
            await disk_create.reconcile(request)
        preview = await disk_create.preview(request)
        with pytest.raises(PermissionError, match="already_claimed"):
            await disk_create.confirm(request, approved=True, confirmation=preview["confirmation"])
        provider.folder_id = "folder-id"
        assert await disk_create.reconcile(request) == "content_verified"
    assert provider.tickets == provider.puts == 1
    assert len(await _receipts(request)) == 1
