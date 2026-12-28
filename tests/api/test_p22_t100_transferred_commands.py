"""An old schedule command must never acquire a second writer after transfer."""

import asyncio
import json

import httpx
import pytest
from sqlalchemy import delete, select, update
from typer.testing import CliRunner

from app.core.database import async_session_maker
from app.core.hashing import get_password_hash
from app.main import create_application
from app.models import Job, User
from app.models.planner import LegacyTaskId, Task, TaskParticipant, TaskTrigger
from cli.commands.tasks import EXIT_TARGET_UNRESOLVED, task_app
from tests.shared.collect_handoff import drill as drill
from tests.shared.fixtures.task_operator import operator as operator
from tests.shared.legacy_schedules import AgentTask, schedule_rows
from tests.shared.legacy_task_creation import create_legacy_schedule, persist_task_create

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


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
