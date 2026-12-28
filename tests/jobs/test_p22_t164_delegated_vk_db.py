"""Delegated VK SEARCH through real SQL credentials, admission, Job claim and dispatch."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import select

from app.api.v2 import tasks as api
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs import dispatcher
from app.models import Job, Source, Tenant, TenantUser, WorkspaceRole
from app.models.identity.user_credential import UserCredential
from app.models.planner import TaskRun
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.social.vk_client import BaseClient
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.types import SourceType
from app.utils.crypto import encrypt_secret
from tests.planner.test_p22_t164_access import grant, guest

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


@pytest.fixture
async def search(workspace, vk_sources, monkeypatch):
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "VK_APP_ID", "test-app")
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    tenant, owner, actor = workspace.tenants[0].id, workspace.user.id, workspace.other_user.id
    methods = ["groups.getById", "users.get", "wall.get", "newsfeed.search"]
    async with async_session_maker() as db, db.begin():
        (await db.get(Tenant, tenant)).plan = "pro"
        member = await db.scalar(select(TenantUser).filter_by(tenant_id=tenant, user_id=actor))
        member.role_id = await db.scalar(select(WorkspaceRole.id).filter_by(codename="analyst"))
        source = await db.get(Source, vk_sources[0])
        source.owner_user_id, source.source_type = owner, SourceType.SEARCH
        source.params = {"query": "synthetic phrase", "token_owner": owner}
        # The owner has another valid token and the collaborator has their own.
        # None of these bindings may be substituted on expiry or revocation.
        for user_id, label in [(owner, "pinned"), (owner, "other"), (actor, "guest")]:
            credential = UserCredential(
                user_id=user_id,
                platform="vk",
                kind="user_token",
                is_active=True,
                secret_encrypted=encrypt_secret(f"synthetic-access-{label}"),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                meta={"vk_method_grants": methods, "vk_method_scopes": {name: [] for name in methods}},
            )
            db.add(credential)
            await db.flush()
            if label == "pinned":
                pin = credential.id
                ciphertext = credential.secret_encrypted
    plan = {
        "bindings": [
            {
                "name": "phrase",
                "resource_id": source.id,
                "capability": "vk.posts.search",
                "vk_access": {"mode": "user", "credential_id": pin},
            }
        ],
        "steps": [{"name": "collect", "operation": "social.collect", "bindings": ["phrase"], "max_items": 2}],
    }
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Delegated synthetic search", visibility="shared"))
        await execution_plan_service.publish(task.id, task.version, json.dumps(plan))
        task = await task_service.get(task.id)
    calls = []

    async def vk_http(_client, method, params, **kwargs):
        calls.append((method, params.get("q"), params.get("access_token")))
        assert kwargs.get("form_data") is True
        assert calls[-1] == ("newsfeed.search", "synthetic phrase", "synthetic-access-pinned")
        return {"response": {"count": 0, "total_count": 0, "items": [], "profiles": [], "groups": []}}

    monkeypatch.setattr(BaseClient, "_make_request", vk_http)
    return SimpleNamespace(
        tenant=tenant,
        actor=actor,
        owner=owner,
        source=source.id,
        pin=pin,
        task=task,
        calls=calls,
        ciphertext=ciphertext,
    )


def _assert_private(search, *responses):
    encoded = json.dumps(jsonable_encoder(responses))
    for secret in (
        "vk_access",
        "credential_id",
        "credential_pin",
        "connection_id",
        "token_owner",
        "synthetic-access-",
        search.ciphertext,
    ):
        assert secret not in encoded


async def _dispatch(search, receipt, expected):
    with tenant_scope(search.tenant):
        result = await dispatcher.run_job_now(receipt.job_id, allow_retry=False)
        assert result["status"] == expected
        async with async_session_maker() as db:
            job = await db.get(Job, receipt.job_id)
            run = await db.get(TaskRun, receipt.run_id)
            assert job.status == run.status == expected
            assert job.task_run_id == run.id and run.job_id == job.id and job.attempts == 1
            assert job.initiated_by_user_id == run.manual_actor_id == run.principal_id == search.actor
            assert run.payer_user_id is None  # Collection alone invokes no model.
            assert (await db.get(UserCredential, search.pin)).user_id == search.owner
            assert (await db.get(Source, search.source)).owner_user_id == search.owner
            return run.result


async def _withdraw(workspace, granted):
    # The first launch moved this task to in_progress. An old settings form
    # cannot revoke a grant until the owner has reloaded the current version.
    with pytest.raises(HTTPException) as stale:
        await grant(workspace, granted)
    assert stale.value.status_code == 409
    with workspace.scope():
        current = await task_service.get(granted.id)
    await grant(workspace, current)


async def test_viewer_then_authorized_launch_uses_exact_owner_pin(workspace, search):
    viewer = await grant(workspace, search.task)
    with guest(workspace):
        _assert_private(search, await api.get_plan(viewer.id, revision=None))
        with pytest.raises(HTTPException) as error:
            await api.run_task(viewer.id, idempotency_key="denied", expected_revision=1)
        assert error.value.status_code == 403
    async with async_session_maker() as db:
        assert not await db.scalar(select(Job.id).filter_by(tenant_id=search.tenant))
        assert not await db.scalar(select(TaskRun.id).filter_by(task_id=viewer.id))
    assert search.calls == []
    granted = await grant(workspace, viewer, run=True)
    with guest(workspace):
        receipt = await api.run_task(granted.id, idempotency_key="delegated", expected_revision=1)
    assert search.calls == []
    await _dispatch(search, receipt, "done")
    assert search.calls == [("newsfeed.search", "synthetic phrase", "synthetic-access-pinned")]
    await _withdraw(workspace, granted)
    with guest(workspace):
        results = await api.run_results(receipt.run_id)
        assert results["run_id"] == receipt.run_id
        _assert_private(search, receipt, await task_run_service.get_receipt(receipt.run_id), results)


@pytest.mark.parametrize("change", ["grant", "connection", "private"])
async def test_queued_delegation_rechecks_access_before_vk(workspace, search, change):
    granted = await grant(workspace, search.task, run=True)
    with guest(workspace):
        receipt = await api.run_task(granted.id, idempotency_key="queued", expected_revision=1)
    if change == "grant":
        await _withdraw(workspace, granted)
    else:
        async with async_session_maker() as db, db.begin():
            if change == "connection":
                (await db.get(UserCredential, search.pin)).is_active = False
            else:
                # One-way classification of this synthetic shared source. The database
                # makes the exact published binding private and inactive (T105).
                (await db.get(Source, search.source)).owner_card_id = granted.id
    outcome = await _dispatch(search, receipt, "failed")
    if change == "grant":
        assert outcome["code"] == "task_authorization_lost"
    with guest(workspace):
        assert (await task_service.get(granted.id)).id == granted.id
        _assert_private(
            search, await task_run_service.get_receipt(receipt.run_id), await api.run_results(receipt.run_id)
        )
        if change == "private":
            with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
                await task_run_service.admit_manual(granted.id, expected_revision=1, request_key="new")
            async with async_session_maker() as db:
                source = await db.get(Source, search.source)
                assert source.owner_card_id == granted.id and source.lane_private and not source.is_active
                assert (await db.scalars(select(Job.id).filter_by(tenant_id=search.tenant))).all() == [receipt.job_id]
    assert search.calls == []
