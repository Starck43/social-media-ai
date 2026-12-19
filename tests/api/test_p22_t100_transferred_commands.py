"""An old schedule command must never acquire a second writer after transfer."""

import asyncio
import json

import httpx
import pytest
from sqlalchemy import select, update
from typer.testing import CliRunner

from app.core.api_scope import TENANT_ID_HEADER
from app.core.database import async_session_maker
from app.core.hashing import get_password_hash
from app.main import create_application
from app.models import AgentTask, Job, PlatformRole, User
from app.models.planner import LegacyTaskId, TaskTrigger
from cli.commands.tasks import EXIT_TARGET_UNRESOLVED, task_app
from cli.commands.work_tasks import app as worktasks
from tests.shared.collect_handoff import switch_collection

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db", "tests.shared.collect_handoff")
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def transferred(drill, workspace, vk_sources):
    with workspace.scope():
        return await switch_collection(workspace, vk_sources[0])


@pytest.fixture
async def client(transferred, workspace):
    password = "synthetic-login-only"
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(User).where(User.id == workspace.user.id).values(hashed_password=get_password_hash(password))
        )
    transport = httpx.ASGITransport(app=create_application(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        login = await http.post("/api/v1/auth/login", data={"username": workspace.user.username, "password": password})
        assert login.status_code == 200
        http.headers["Authorization"] = "Bearer " + login.json()["access_token"]
        http.headers[TENANT_ID_HEADER] = str(workspace.tenants[0].id)
        yield http


async def test_transferred_requests_only_offer_scoped_resolution(client, transferred, workspace):
    schedule_id, armed = transferred
    old = f"/api/v1/tasks/{schedule_id}"
    resolver = f"/api/v2/tasks/legacy/agent/{schedule_id}"
    foreign = {TENANT_ID_HEADER: str(workspace.tenants[1].id)}
    assert (await client.delete(old, headers=foreign)).status_code == 404
    assert (await client.get(resolver, headers=foreign)).status_code == 404
    for method, path, data in (
        ("PATCH", "/pause", None),
        ("PATCH", "/pause?resume=true", None),
        ("PATCH", "", {"name": "Unexpected change"}),
        ("DELETE", "", None),
        ("POST", "/run", {}),
    ):
        result = await client.request(method, old + path, json=data)
        assert result.status_code == 409, (method, path, result.text)
        assert result.json()["detail"] == {"code": "execution_transferred", "resolve": resolver}
    assert (await client.get(resolver)).json()["task"]["id"] == armed.task_id
    assert (await client.get(old)).json()["name"] == "Edited collection"
    async with async_session_maker() as db:
        trigger = await db.get(TaskTrigger, armed.trigger_id)
        assert trigger.enabled and trigger.next_due_at == armed.next_due_at
        assert not await db.scalar(select(Job.id).where(Job.tenant_id == workspace.tenants[0].id))


async def test_confirmed_delete_does_not_release_old_writer(client, transferred, workspace):
    schedule_id, armed = transferred
    card = f"/api/v2/tasks/{armed.task_id}"
    preview = await client.post(card + "/delete/preview", json={"scope": "occurrence"})
    assert preview.status_code == 200, preview.text
    payload = {"scope": "occurrence", "confirmation": preview.json()["confirmation"]}
    assert (await client.post(card + "/delete", json=payload)).status_code == 200
    assert (await client.get(card)).status_code == 404
    assert (await client.get(f"/api/v2/tasks/legacy/agent/{schedule_id}")).status_code == 404
    response = await client.patch(f"/api/v1/tasks/{schedule_id}/pause?resume=true")
    assert response.status_code == 409
    with workspace.scope():
        legacy = await AgentTask.objects.get(id=schedule_id)
        assert not legacy.is_active and legacy.next_run_at is None
    async with async_session_maker() as db:
        alias = (
            await db.scalars(
                select(LegacyTaskId).filter_by(
                    tenant_id=workspace.tenants[0].id, legacy_namespace="agent", legacy_id=schedule_id
                )
            )
        ).one()
        assert alias.task_id is None and alias.resolution == "unresolved"
        assert alias.details["execution_owner"] == "task_trigger" and alias.details["deleted"] is True


async def test_cli_refuses_old_writer_then_member_controls_only_reviewed_schedule(client, transferred, workspace):
    schedule_id, armed = transferred
    async with async_session_maker() as db, db.begin():
        role = await db.scalar(select(PlatformRole.id).filter_by(codename="admin"))
        await db.execute(update(User).where(User.id == workspace.other_user.id).values(role_id=role))
    tenant = str(workspace.tenants[0].id)
    operator = ["--operator-user", str(workspace.other_user.id)]
    for command in ("pause", "remove"):
        args = [*operator, command, "Edited collection", "--tenant", tenant]
        result = await asyncio.to_thread(CliRunner().invoke, task_app, args)
        assert result.exit_code == EXIT_TARGET_UNRESOLVED, (result.output, result.exception)
        assert f"resolve agent {schedule_id}" in result.output

    member = ["--tenant", tenant, "--user", str(workspace.user.id)]
    resolved = await asyncio.to_thread(CliRunner().invoke, worktasks, [*member, "resolve", "agent", str(schedule_id)])
    assert resolved.exit_code == 0, (resolved.output, resolved.exception)
    task_id = json.loads(resolved.stdout)["task"]["id"]
    assert task_id == armed.task_id
    path = f"/api/v2/tasks/{task_id}/schedule"
    command = {"expected_version": armed.task_version, "revision": armed.revision, "enabled": False}
    paused = await client.post(path, json=command)
    assert paused.status_code == 200 and not paused.json()["enabled"]
    assert (await client.post(path, json=command)).status_code == 409
    args = [
        *member,
        "schedule",
        str(task_id),
        "--revision",
        str(armed.revision),
        "--on",
        "--version",
        str(paused.json()["task_version"]),
    ]
    resumed = await asyncio.to_thread(CliRunner().invoke, worktasks, args)
    assert resumed.exit_code == 0, (resumed.output, resumed.exception)
    assert json.loads(resumed.stdout)["enabled"]
    with workspace.scope():
        assert not (await AgentTask.objects.get(id=schedule_id)).is_active
