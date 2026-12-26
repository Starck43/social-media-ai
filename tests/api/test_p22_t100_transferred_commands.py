"""An old schedule command must never acquire a second writer after transfer."""

import asyncio
import json

import httpx
import pytest
from sqlalchemy import delete, select, update
from typer.testing import CliRunner

from app.core.api_scope import TENANT_ID_HEADER
from app.core.database import async_session_maker
from app.core.hashing import get_password_hash
from app.main import create_application
from app.models import Job, PlatformRole, User
from app.models.planner import LegacyTaskId, Task, TaskParticipant, TaskTrigger
from cli.commands.tasks import EXIT_TARGET_UNRESOLVED, task_app
from cli.commands.work_tasks import app as worktasks
from tests.shared.collect_handoff import drill as drill
from tests.shared.collect_handoff import switch_collection
from tests.shared.legacy_schedules import AgentTask, schedule_rows
from tests.shared.legacy_task_creation import create_legacy_schedule, persist_task_create

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def transferred(drill, workspace, vk_sources):
    with workspace.scope():
        return await switch_collection(workspace, vk_sources[0])


@pytest.fixture
async def reversed_transfer(drill, workspace, vk_sources):
    """Seed an issued transfer. Creating fresh consent for the retired payer is forbidden."""
    from app.services.execution_plan_contracts import Binding, map_social_plan
    from app.services.planner.canonical_tasks import CreateTask, task_service
    from app.services.task_creation import prepare_task_plan_create
    from app.services.task_execution_plans import execution_plan_service
    from app.services.task_run_triggers import task_trigger_service
    from tests.shared.maintenance_storage import without_schedules

    sources = [vk_sources[0]]
    cron = "0 9 * * *"
    prepared = prepare_task_plan_create(
        {},
        {
            "source_scope": "selected",
            "source_ids": sources,
            "window": {"type": "rolling", "days": 3},
            "vk_access": {"mode": "api"},
            "trigger": {"type": "schedule", "cron": cron, "timezone": "Europe/Kirov"},
        },
        job_type="collect",
    )
    plan = map_social_plan(
        prepared.payload,
        job_type="collect",
        bindings=(Binding(name="vk", capability="vk.posts.read", resource_id=sources[0], vk_access={"mode": "api"}),),
    )
    with workspace.scope():
        # Authorize the canonical trigger only under sealed storage. Reintroduce the
        # historic alias afterwards to exercise the old commands across a reversal.
        async with without_schedules(seal=True):
            task = await task_service.create(CreateTask(title="Edited collection"))
            revision = await execution_plan_service.publish(
                task.id, task.version, plan.model_dump_json(), require_runnable=True
            )
            armed = await task_trigger_service.configure(
                task.id, revision=revision.revision, expected_version=revision.task_version, enabled=True
            )
        async with async_session_maker() as db, db.begin():
            row = await persist_task_create(
                db,
                task_values=dict(
                    name="Edited collection",
                    job_type="collect",
                    cron_expr=cron,
                    payload=prepared.payload,
                    is_active=False,
                ),
                source_ids=sources,
                tenant_id=workspace.tenants[0].id,
                attach_to_task_id=task.id,
            )
            alias = (
                await db.scalars(
                    select(LegacyTaskId).filter_by(
                        tenant_id=row.tenant_id, legacy_namespace="agent", legacy_id=row.id, resolution="mapped"
                    )
                )
            ).one()
            assert alias.task_id == armed.task_id and not row.is_active
            alias.details = {
                **alias.details,
                "execution_owner": "task_trigger",
                "handoff_version": armed.task_version,
                "first_due": armed.next_due_at.isoformat(),
            }
            return row.id, armed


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
        legacy = await schedule_rows.get(id=schedule_id)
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


@pytest.fixture
async def operator(workspace):
    async with async_session_maker() as db, db.begin():
        role = await db.scalar(select(PlatformRole.id).filter_by(codename="admin"))
        await db.execute(update(User).where(User.id == workspace.other_user.id).values(role_id=role))
    actor = await User.objects.prefetch_related("role").get(id=workspace.other_user.id, is_active=True)
    assert actor.is_platform_admin
    return actor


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
        assert not (await schedule_rows.get(id=schedule_id)).is_active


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


async def test_agent_and_admin_cannot_reuse_a_transferred_schedule(workspace, reversed_transfer, operator):
    from types import SimpleNamespace

    from app.admin.views import AgentTaskAdmin
    from tests.shared import legacy_agent_writers as tasks

    schedule_id, armed = reversed_transfer
    with workspace.scope():
        for operation, params in (
            (tasks.task_pause, {"pause": False}),
            (tasks.task_update, {"cron": "0 11 * * *"}),
            (tasks.task_remove, {}),
        ):
            result = await operation("Edited collection", **params)
            assert result["code"] == "execution_transferred" and result["error"]
            assert result["task_url"] == f"/web/tasks/legacy/agent/{schedule_id}"
        request = SimpleNamespace(
            state=SimpleNamespace(admin_user=operator),
            session={},
            url_for=lambda *args, **kwargs: "/admin/tasks",
        )
        response = await AgentTaskAdmin()._run_task_now(request, schedule_id)
        assert response.status_code == 303
        assert not request.session
        assert not (await schedule_rows.get(id=schedule_id)).is_active

    async with async_session_maker() as db:
        trigger = await db.get(TaskTrigger, armed.trigger_id)
        assert trigger.enabled and trigger.next_due_at == armed.next_due_at
        assert not await db.scalar(select(Job.id).where(Job.tenant_id == workspace.tenants[0].id))


async def test_onboarding_uses_visible_canonical_card_and_never_dispatches(drill, workspace):
    import re

    password = "synthetic-onboarding"
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(User).where(User.id == workspace.user.id).values(hashed_password=get_password_hash(password))
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_application()), base_url="http://testserver"
    ) as http:

        def csrf(page):
            return re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)

        login = await http.get("/web/login")
        await http.post(
            "/web/login", data={"_csrf": csrf(login), "username": workspace.user.username, "password": password}
        )
        page = await http.get("/web/onboarding")
        assert page.status_code == 200
        assert 'action="/web/tasks"' not in page.text
        assert 'href="/web/tasks/new"' in page.text
        editor = await http.get("/web/tasks/new")
        assert editor.status_code == 200
        for old in ("/web/tasks", "/tasks"):
            response = await http.post(
                old, data={"_csrf": csrf(editor), "name": "old", "job_type": "collect", "cron_custom": "@once"}
            )
            assert response.status_code == 303 and response.headers["location"] == "/web/tasks/new"
            editor = await http.get("/web/tasks/new")
        saved = await http.post("/web/tasks/new", data={"_csrf": csrf(editor), "title": "First manual card"})
        assert saved.status_code == 303
        after = await http.get("/web/onboarding")
        assert "Задача создана" in after.text
        async with async_session_maker() as db:
            assert not await db.scalar(select(AgentTask.id).where(AgentTask.tenant_id == workspace.tenants[0].id))
            assert not await db.scalar(select(Job.id).where(Job.tenant_id == workspace.tenants[0].id))

        tenant = workspace.tenants[0].id
        async with async_session_maker() as db, db.begin():
            card_id = (await db.scalars(select(Task.id).where(Task.tenant_id == tenant))).one()
            await db.execute(delete(TaskParticipant).where(TaskParticipant.task_id == card_id))
            await db.execute(
                update(Task)
                .where(Task.id == card_id)
                .values(owner_user_id=workspace.other_user.id, assignee_id=None, visibility="private")
            )
        private = await http.get("/web/onboarding")
        assert 'href="/web/tasks/new"' in private.text and "Задача создана" not in private.text
        async with async_session_maker() as db, db.begin():
            await db.execute(update(Task).where(Task.id == card_id).values(visibility="workspace"))
        shared = await http.get("/web/onboarding")
        assert "Задача создана" in shared.text and 'href="/web/tasks/new"' not in shared.text


@pytest.mark.parametrize(("source", "error"), [("2147483647", "Unknown source"), ("bad", "Specify numeric source IDs")])
async def test_operator_oneoff_unknown_source_leaves_no_schedule(drill, workspace, operator, source, error):
    tenant = workspace.tenants[0].id
    args = ["--operator-user", str(operator.id), "collect", "--tenant", str(tenant), "--sources", source]
    result = await asyncio.to_thread(CliRunner().invoke, task_app, args)
    assert result.exit_code == EXIT_TARGET_UNRESOLVED and "worktasks" in result.output
    # Exercise input validation separately on the unregistered compatibility adapter.
    import typer

    from tests.shared.legacy_cli_writers import _make_task_run_command

    legacy = typer.Typer()
    legacy.command()(_make_task_run_command("collect"))
    from app.core.permissions import permission_scope

    with permission_scope(operator):
        result = await asyncio.to_thread(CliRunner().invoke, legacy, args[3:])
    assert result.exit_code != 0 and error in result.output
    async with async_session_maker() as db:
        assert not await db.scalar(select(AgentTask.id).where(AgentTask.tenant_id == tenant))
        assert not await db.scalar(select(Job.id).where(Job.tenant_id == tenant))


async def test_raw_oneoff_requires_create_before_source_processing(drill, workspace):
    from fastapi import HTTPException

    from app.types import ActionType
    from tests.shared.legacy_api_writers import run_task_oneoff

    with workspace.scope(grants=frozenset({("agenttask", ActionType.UPDATE)})):
        with pytest.raises(HTTPException) as denied:
            await run_task_oneoff("collect", {}, [2147483647], None, workspace.user)
        assert denied.value.status_code == 403
        assert denied.value.detail == "Missing permission: agenttask.create"


async def test_installed_cli_exposes_member_commands_and_never_mutates_by_name(drill, workspace, operator):
    from cli.main import app

    tenant = workspace.tenants[0].id
    with workspace.scope():
        schedule = await create_legacy_schedule(
            name="Old schedule", job_type="collect", cron_expr="0 8 * * *", is_active=False
        )
    for command, options in (("pause", ["--resume"]), ("update", ["--cron", "0 9 * * *"]), ("remove", [])):
        args = ["task", "--operator-user", str(operator.id), command, schedule.name, "--tenant", str(tenant), *options]
        result = await asyncio.to_thread(CliRunner().invoke, app, args)
        assert result.exit_code == EXIT_TARGET_UNRESOLVED, (result.output, result.exception)
        assert f"resolve agent {schedule.id}" in result.output
    with workspace.scope():
        current = await schedule_rows.get(id=schedule.id)
        assert current and not current.is_active and current.cron_expr == "0 8 * * *"
    for command in ("add", "collect", "digest", "analyze", "prune", "learn", "reflect"):
        args = ["task", "--operator-user", str(operator.id), "--output", "json", command, "--tenant", str(tenant)]
        result = await asyncio.to_thread(CliRunner().invoke, app, args)
        assert result.exit_code == EXIT_TARGET_UNRESOLVED, (result.output, result.exception)
        assert "worktasks" in json.loads(result.stdout)["error"]["message"]
    # Even complete pre-upgrade arguments cannot create a second schedule or enqueue work.
    old_add = [
        "task",
        "--operator-user",
        str(operator.id),
        "add",
        "Research",
        "@once",
        "collect",
        "--tenant",
        str(tenant),
    ]
    refusal = await asyncio.to_thread(CliRunner().invoke, app, old_add)
    assert refusal.exit_code == EXIT_TARGET_UNRESOLVED and "worktasks" in refusal.output
    async with async_session_maker() as db:
        assert (await db.scalars(select(AgentTask.id).where(AgentTask.tenant_id == tenant))).all() == [schedule.id]
        assert not await db.scalar(select(Job.id).where(Job.tenant_id == tenant))
    help_page = await asyncio.to_thread(CliRunner().invoke, app, ["worktasks", "--help"])
    assert help_page.exit_code == 0 and "schedule" in help_page.output


async def test_retired_v1_never_creates_or_launches_and_preserves_reads(client, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        row = await create_legacy_schedule(
            name="Unmapped schedule", job_type="collect", cron_expr="0 8 * * *", is_active=False
        )
    root = "/api/v1/tasks"
    for path in ("", "/run", "/run/plan"):
        response = await client.post(root + path, json={"name": "No copy", "cron_expr": "@once", "job_type": "collect"})
        assert response.status_code == 409 and "location" not in response.headers
        assert "POST /api/v2/tasks" in response.json()["detail"]["commands"]
    old = f"{root}/{row.id}"
    for method, path in (("PATCH", ""), ("PATCH", "/pause?resume=true"), ("DELETE", ""), ("POST", "/run")):
        response = await client.request(method, old + path)
        assert response.status_code == 409 and "location" not in response.headers
        detail = response.json()["detail"]
        assert detail["code"] == "legacy_write_retired"
        assert detail["resolve"] == f"/api/v2/tasks/legacy/agent/{row.id}"
        assert (await client.get(detail["resolve"])).status_code == 404
    assert (await client.get(old)).json()["name"] == row.name
    with workspace.scope():
        assert not (await schedule_rows.get(id=row.id)).is_active
    async with async_session_maker() as db:
        assert not await db.scalar(select(AgentTask.id).filter_by(tenant_id=tenant, name="No copy"))
        assert not await db.scalar(select(Job.id).where(Job.tenant_id == tenant))


@pytest.mark.parametrize("operation", ["list", "name", "report"])
async def test_operator_schedule_reads_across_retirement(drill, workspace, operator, operation):
    from app.services.task_digest_delivery import _bind_report
    from cli.main import app
    from tests.shared.maintenance_storage import observed_schedule_imports, without_schedules

    own, other = workspace.tenants

    async def invoke(*args, user=operator.id):
        return await asyncio.to_thread(CliRunner().invoke, app, ["task", "--operator-user", str(user), *args])

    async def check(expected):
        if operation == "list":
            result = await invoke("--output", "json", "list")
            assert result.exit_code == 0, (result.output, result.exception)
            assert "hidden-payload" not in result.output
            assert json.loads(result.stdout)["data"] == expected
        elif operation == "name":
            result = await invoke("pause", "Same name", "--tenant", str(own.id))
            assert result.exit_code == EXIT_TARGET_UNRESOLVED and "worktasks" in result.output
            if expected:
                assert f"resolve agent {expected[0]['id']}" in result.output
                assert f"resolve agent {expected[1]['id']}" not in result.output
            else:
                assert "resolve agent" not in result.output
        else:
            with pytest.raises(ValueError, match="Retained task run unavailable"):
                await _bind_report(71, 79)

    with workspace.scope():
        await check([])
        async with without_schedules(seal=True):
            await check([])
        async with async_session_maker() as db, db.begin():
            schedules = [
                AgentTask(
                    tenant_id=t.id,
                    name="Same name",
                    is_active=False,
                    cron_expr="0 7 * * *",
                    job_type="collect",
                    payload={"key": "hidden-payload"},
                    last_status="failed",
                )
                for t in (own, other)
            ]
            db.add_all(schedules)
            await db.flush()
            expected = [
                dict(
                    id=row.id,
                    workspace=t.slug,
                    name=row.name,
                    cron=row.cron_expr,
                    job=row.job_type,
                    active=False,
                    next_run_at=None,
                    last_status="failed",
                )
                for row, t in zip(schedules, (own, other))
            ]
        with observed_schedule_imports() as imports:
            await check(expected)
        assert not imports
        if operation == "list":
            from app.core.permissions import permission_scope

            # An explicit invalid identity cannot borrow the host operator.
            with permission_scope(operator):
                for user_id in (workspace.user.id, 2147483647):
                    denied = await invoke("--output", "json", "list", user=user_id)
                    assert denied.exit_code == 4 and "Same name" not in denied.output
                    assert json.loads(denied.stdout)["error"]["code"] == "operator_required"
        if operation == "report":
            from tests.shared.legacy_enqueue import enqueue_legacy_job

            job = await enqueue_legacy_job("analyze", {}, agent_task_id=schedules[0].id)
            async with async_session_maker() as db, db.begin():
                await db.execute(update(Job).where(Job.id == job.id).values(status="done"))
            with pytest.raises(ValueError, match="Generated task digest unavailable"):
                await _bind_report(schedules[0].id, job.id)
            with pytest.raises(ValueError, match="Retained task run unavailable"):
                await _bind_report(schedules[1].id, job.id)
