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
from app.models import Job, User
from app.models.planner import LegacyTaskId, Task, TaskTrigger
from cli.commands.tasks import EXIT_TARGET_UNRESOLVED, task_app
from cli.commands.work_tasks import app as worktasks
from tests.shared.fixtures.task_operator import operator as operator

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def transferred(workspace, vk_sources):
    """On Initial the issued identity survives only as a scoped alias."""
    from app.services.planner.canonical_tasks import CreateTask, task_service
    from app.services.task_execution_plans import execution_plan_service
    from app.services.task_run_triggers import task_trigger_service
    from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect

    with workspace.scope():
        task = await task_service.create(CreateTask(title="Edited collection"))
        revision = await execution_plan_service.publish(
            task.id, task.version, _vk_collect(vk_sources[0]), require_runnable=True
        )
        armed = await task_trigger_service.configure(
            task.id, revision=revision.revision, expected_version=revision.task_version, enabled=True
        )
        schedule_id = task.id + 10000
        async with async_session_maker() as db, db.begin():
            db.add(
                LegacyTaskId(
                    tenant_id=workspace.tenants[0].id,
                    legacy_namespace="agent",
                    legacy_id=schedule_id,
                    task_id=task.id,
                    details={
                        "execution_owner": "task_trigger",
                        "handoff_version": armed.task_version,
                        "first_due": armed.next_due_at.isoformat(),
                    },
                )
            )
        return schedule_id, armed


@pytest.fixture
async def client(workspace):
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
        try:
            yield http
        finally:
            from datetime import datetime, timedelta, timezone

            from app.models.managers.action_audit_event_manager import ActionAuditEventManager

            with workspace.scope():
                while await ActionAuditEventManager().delete_expired(
                    now=datetime.now(timezone.utc) + timedelta(days=3660)
                ):
                    pass


async def test_transferred_requests_require_scoped_resolution_before_v2_commands(client, transferred, workspace):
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
        card = "/api/v2/tasks/{task_id}"
        commands = {
            ("PATCH", "/pause"): [f"POST {card}/schedule"],
            ("PATCH", "/pause?resume=true"): [f"POST {card}/schedule"],
            ("PATCH", ""): [f"PATCH {card}"],
            ("DELETE", ""): [f"POST {card}/delete/preview", f"POST {card}/delete"],
            ("POST", "/run"): [f"POST {card}/runs"],
        }
        assert result.json()["detail"] == {
            "code": "execution_transferred",
            "resolve": resolver,
            "after_resolution": commands[method, path],
        }
        assert "location" not in result.headers
    assert (await client.get(resolver)).json()["task"]["id"] == armed.task_id
    # A transfer grants a resolver, never a fabricated schedule read or a payer.
    assert (await client.get(old)).status_code == 404
    from app.models.managers.personal_billing_manager import PersonalBillingError
    from app.services.billing.payer import consent_current_user_as_task_payer, resolve_scheduled_task_payer

    with workspace.scope():
        with pytest.raises(PersonalBillingError, match="retired_schedule_reference"):
            await consent_current_user_as_task_payer(schedule_id)
        with pytest.raises(PersonalBillingError, match="retired_schedule_reference"):
            await resolve_scheduled_task_payer(task_id=schedule_id, tenant_id=workspace.tenants[0].id)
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
    # Tombstones cannot authorize guidance or disclose the former card.
    assert response.status_code == 404 and "location" not in response.headers
    async with async_session_maker() as db:
        assert await db.get(TaskTrigger, armed.trigger_id) is None
        assert not await db.scalar(select(Job.id).filter_by(tenant_id=workspace.tenants[0].id))
        alias = (
            await db.scalars(
                select(LegacyTaskId).filter_by(
                    tenant_id=workspace.tenants[0].id, legacy_namespace="agent", legacy_id=schedule_id
                )
            )
        ).one()
        assert alias.task_id is None and alias.resolution == "unresolved"
        assert alias.details["execution_owner"] == "task_trigger" and alias.details["deleted"] is True


async def test_cli_refuses_old_writer_then_member_controls_only_reviewed_schedule(
    client, transferred, workspace, operator
):
    schedule_id, armed = transferred
    tenant = str(workspace.tenants[0].id)
    operator_args = ["--operator-user", str(operator.id)]
    for command in ("pause", "remove"):
        args = [*operator_args, command, "Edited collection", "--tenant", tenant]
        result = await asyncio.to_thread(CliRunner().invoke, task_app, args)
        assert result.exit_code == EXIT_TARGET_UNRESOLVED, (result.output, result.exception)
        assert "worktasks" in result.output and "resolve agent" not in result.output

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
    async with async_session_maker() as db:
        trigger = (await db.scalars(select(TaskTrigger).filter_by(task_id=task_id))).one()
        assert trigger.id == armed.trigger_id and trigger.enabled
        assert not await db.scalar(select(Job.id).filter_by(tenant_id=workspace.tenants[0].id))


async def test_member_revision_history_sync_and_append_only_rollback(client, workspace, vk_sources):
    from app.models import AgentScenario, TenantUser
    from app.services.planner.canonical_tasks import CreateTask, task_service
    from app.services.task_execution_plans import execution_plan_service

    tenant = workspace.tenants[0].id
    member = ["--tenant", str(tenant), "--user", str(workspace.user.id)]

    async def cli(command, *args):
        return await asyncio.to_thread(CliRunner().invoke, worktasks, [*member, command, str(card.id), *args])

    with workspace.scope():
        card = await task_service.create(CreateTask(title="Review only"))
        async with async_session_maker() as db, db.begin():
            scenario = AgentScenario(tenant_id=tenant, name="Synthetic", base_prompt="Private method one")
            db.add(scenario)
            await db.flush()
        plan = {
            "version": 1,
            "dry_run": True,
            "bindings": [
                {
                    "name": "feed",
                    "capability": "vk.posts.read",
                    "resource_id": vk_sources[0],
                    "vk_access": {"mode": "api"},
                }
            ],
            "steps": [
                {
                    "name": "collect",
                    "operation": "social.collect",
                    "bindings": ["feed"],
                    "window": {"type": "rolling", "days": 7},
                },
                {
                    "name": "analyze",
                    "operation": "social.analyze",
                    "inputs": {"posts": ["collect"]},
                    "scenario_id": scenario.id,
                },
            ],
        }
        first = await execution_plan_service.publish(card.id, card.version, json.dumps(plan))
        async with async_session_maker() as db, db.begin():
            (await db.get(AgentScenario, scenario.id)).base_prompt = "Private method two"

    path = f"/api/v2/tasks/{card.id}/plan"
    history = await client.get(path + "/revisions")
    assert history.status_code == 200, history.text
    assert history.json()["drift"]["drifted"] and "Private method" not in history.text
    listing = await cli("revisions")
    assert listing.exit_code == 0 and json.loads(listing.stdout) == history.json()
    assert (await client.get(path + "/revisions?limit=51")).status_code == 422
    assert (
        await client.get(path + "/revisions", headers={TENANT_ID_HEADER: str(workspace.tenants[1].id)})
    ).status_code == 404
    for verb in ("sync-scenario", "rollback"):
        assert (await client.post(path + "/" + verb, json={})).status_code == 422

    sync = {"expected_version": first.task_version}
    synced = await client.post(path + "/sync-scenario", json=sync)
    assert synced.status_code == 200 and synced.json()["status"] == "synced", synced.text
    assert (await client.post(path + "/sync-scenario", json=sync)).status_code == 409
    version = synced.json()["task_version"]
    rollback = {"target_revision": 1, "expected_version": version}
    restored = await cli("rollback-revision", "--target-revision", "1", "--version", str(version))
    assert restored.exit_code == 0, (restored.output, restored.exception)
    third = json.loads(restored.stdout)
    assert third["revision"] == 3 and third["rolled_back_from"] == 1
    assert (await client.post(path + "/rollback", json=rollback)).status_code == 409
    again = await cli("sync-scenario", "--version", str(third["task_version"]))
    assert again.exit_code == 0 and json.loads(again.stdout)["revision"] == 4
    rollback["expected_version"] = json.loads(again.stdout)["task_version"]
    final = await client.post(path + "/rollback", json=rollback)
    assert final.status_code == 200 and final.json()["revision"] == 5, final.text
    current = (await client.get(path + "/revisions")).json()
    assert [r["revision"] for r in current["revisions"]] == [5, 4, 3, 2, 1]
    assert current["drift"]["drifted"]
    async with async_session_maker() as db, db.begin():
        assert not await db.scalar(select(Job.id).where(Job.tenant_id == tenant))
        await db.execute(
            update(TenantUser).filter_by(tenant_id=tenant, user_id=workspace.user.id).values(is_active=False)
        )
    assert (await client.get(path + "/revisions")).status_code == 403
    assert (await cli("revisions")).exit_code == 1


async def test_retired_v1_never_creates_or_launches_and_preserves_reads(client, workspace):
    from datetime import datetime, timezone

    from app.core.pii import encrypt_pii
    from app.services.planner.canonical_tasks import CreateTask, task_service
    from app.services.planner.legacy_fingerprint import fingerprint

    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Edited card"))
    issued = task.id + 10000
    digest = fingerprint([tenant, issued])
    now = datetime.now(timezone.utc)
    async with async_session_maker() as db, db.begin():
        (await db.get(Task, task.id)).recurrence_source = "legacy_agent"
        db.add(
            LegacyTaskId(
                tenant_id=tenant,
                legacy_namespace="agent",
                legacy_id=issued,
                task_id=task.id,
                source_fingerprint=digest,
                source_updated_at=now,
                details={
                    "source_table": "agent_tasks",
                    "attached": False,
                    "job_type": "collect",
                    "cron_expr": "0 8 * * *",
                    "is_active": False,
                    "next_run_at": None,
                    "agent_scenario_id": None,
                    "payload_keys": [],
                    "source_ids": [],
                    "retained_dates": {"created_at": now.isoformat(), "last_run_at": None},
                    "retained_result": {"last_status": "ok", "launch_job_id": None},
                    "retained_name": encrypt_pii(f"schedule:v1:{tenant}:{issued}:{task.id}:{digest}:Issued schedule"),
                },
            )
        )
        db.add(LegacyTaskId(tenant_id=tenant, legacy_namespace="agent", legacy_id=issued + 1, resolution="unresolved"))
    root = "/api/v1/tasks"
    for path in ("", "/run", "/run/plan"):
        response = await client.post(root + path, json={"name": "No copy", "cron_expr": "@once", "job_type": "collect"})
        assert response.status_code == 409 and "location" not in response.headers
        assert "POST /api/v2/tasks" in response.json()["detail"]["commands"]
    old = f"{root}/{issued}"
    for method, path in (("PATCH", ""), ("PATCH", "/pause?resume=true"), ("DELETE", ""), ("POST", "/run")):
        response = await client.request(method, old + path)
        assert response.status_code == 409 and "location" not in response.headers
        detail = response.json()["detail"]
        assert detail["code"] == "legacy_write_retired"
        assert detail["resolve"] == f"/api/v2/tasks/legacy/agent/{issued}"
        assert (await client.get(detail["resolve"])).json()["task"]["id"] == task.id
        assert (await client.request(method, f"{root}/{issued+1}" + path)).status_code == 404
    assert (await client.get(f"/api/v2/tasks/legacy/agent/{issued+1}")).status_code == 404
    frozen = (await client.get(old)).json()
    assert frozen["name"] == "Issued schedule" and not frozen["is_active"] and frozen["next_run_at"] is None
    assert (await client.get(old, headers={TENANT_ID_HEADER: str(workspace.tenants[1].id)})).status_code == 404
    async with async_session_maker() as db:
        assert (await db.scalars(select(Task.id).filter_by(tenant_id=tenant))).all() == [task.id]
        assert not await db.scalar(select(TaskTrigger.id).filter_by(task_id=task.id))
        assert not await db.scalar(select(Job.id).where(Job.tenant_id == tenant))
