"""Signed, read-only ASGI probes across loss and restoration of the old schedule tables."""

import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, update

from app.core.config import settings
from app.core.database import async_engine, async_session_maker
from app.core.hashing import get_password_hash
from app.core.tenant_context import tenant_scope
from app.main import create_application
from app.models import User
from app.models.planner import Task, TaskTrigger
from app.services.workspace.task_queries import scheduled_in_range
from app.services.workspace.task_surface import calendar_view
from app.types import ActionType
from app.web.dashboard import _offers, _recent_tasks
from tests.shared.maintenance_storage import without_schedules
from tests.web.test_p22_t132_feed_db import _record, _task

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_signed_home_and_chat_without_schedules(workspace, monkeypatch):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires private socket-only T85 cluster")
    tenant = workspace.tenants[0]
    actor = workspace.user
    task = await _task(workspace, 0, "Synthetic daily schedule")
    await _record(task, actor, completions=[], scheduled=True)
    now = datetime.now(timezone.utc)
    password = "disposable-t101-home-check"
    async with async_session_maker() as db, db.begin():
        await db.execute(update(User).where(User.id == actor.id).values(hashed_password=get_password_hash(password)))
        await db.execute(
            update(TaskTrigger)
            .where(TaskTrigger.tenant_id == tenant.id, TaskTrigger.task_id == task.id)
            .values(enabled=True, next_due_at=now)
        )
    with monkeypatch.context() as patch:
        patch.setattr(settings, "ENVIRONMENT", "development")
        app = create_application()

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="https://home-drill.invalid"
    ) as client:
        login = await client.get("/web/login")
        token = BeautifulSoup(login.text, "html.parser").select_one('input[name="_csrf"]')["value"]
        signed = await client.post(
            "/web/login", data={"username": actor.username, "password": password, "_csrf": token}
        )
        assert signed.status_code in {302, 303}
        selected = await client.post("/web/workspaces/select", data={"tenant_id": tenant.id, "_csrf": token})
        assert selected.status_code in {302, 303}

        launch_keys = []

        async def probe():
            with workspace.scope():
                assert await _recent_tasks(tenant.id) == [{"id": task.id, "next_run_at": now}]
            legacy = []

            def trace(conn, cursor, statement, parameters, context, many):
                if re.search(r"\b(agent_tasks|agent_task_sources)\b", statement, re.I):
                    legacy.append(True)

            event.listen(async_engine.sync_engine, "before_cursor_execute", trace)
            try:
                calendar = await client.get("/web/tasks/calendar")
                home = await client.get("/web/")
                main = await client.get("/web/chat")
                chat = await client.get("/web/chat", params={"conversation": f"task:{task.id}"})
            finally:
                event.remove(async_engine.sync_engine, "before_cursor_execute", trace)
            row = f'[data-today-item="plan:task:{tenant.id}:{task.id}"]'
            dom = BeautifulSoup(home.text, "html.parser")
            count = len(dom.select(row))
            form = dom.select_one(f'{row} form[data-task-run-form][action="/web/tasks/{task.id}/run"]')
            assert form is not None and form["method"] == "post"
            assert form.select_one('input[name="expected_revision"]')["value"] == "1"
            key = form.select_one('input[name="request_key"]')["value"]
            assert key and len(key) <= 128
            launch_keys.append(key)
            match = re.search(r"window.__chatConversation = (.+);", chat.text)
            target = json.loads(match[1]) if match else {}
            return (
                calendar.status_code,
                len(
                    BeautifulSoup(calendar.text, "html.parser").select(
                        f'[data-calendar-item][data-kind="Запуск"][data-calendar-card-id="{task.id}"]'
                    )
                ),
                home.status_code,
                main.status_code,
                chat.status_code,
                count,
                target.get("value") == f"task:{task.id}" and target.get("available"),
                len(legacy),
            )

        before = await probe()
        async with without_schedules(seal=True):
            during = await probe()
        after = await probe()
        assert [before, during, after] == [(200, 1, 200, 200, 200, 1, True, 0)] * 3
        assert len(set(launch_keys)) == 3, "fresh pages must allow a new run of the unchanged revision"


async def test_upcoming_schedules_filter_before_the_limit(workspace):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires private socket-only T85 cluster")
    tenant, other = workspace.tenants
    now = datetime.now(timezone.utc)
    tasks = [await _task(workspace, 0, f"Synthetic schedule {i}") for i in range(9)]
    for task in tasks:
        await _record(task, workspace.user, completions=[], scheduled=True)
    async with async_session_maker() as db, db.begin():
        for i, task in enumerate(tasks[1:], 1):
            await db.execute(
                update(TaskTrigger)
                .where(TaskTrigger.tenant_id == tenant.id, TaskTrigger.task_id == task.id)
                .values(enabled=True, next_due_at=now + timedelta(minutes=i))
            )
        for task, updates in zip(
            tasks[1:5],
            [
                {"paused_at": now, "paused_by_user_id": workspace.user.id},
                {"status": "done", "completed_at": now},
                {"visibility": "private", "owner_user_id": workspace.other_user.id, "assignee_id": None},
                {"due_at": now},
            ],
        ):
            await db.execute(update(Task).where(Task.tenant_id == tenant.id, Task.id == task.id).values(**updates))
    with workspace.scope():
        async with async_session_maker() as db:
            runs = await scheduled_in_range(
                db, (tenant.id, workspace.user.id, "owner"), start_utc=now, end_utc=now + timedelta(minutes=9)
            )
        assert [run["task_id"] for run in runs] == [t.id for t in tasks[4:]]
        assert [item["id"] for item in await _recent_tasks(tenant.id)] == [t.id for t in tasks[5:8]]
        assert await _recent_tasks(other.id) == []
        with tenant_scope(tenant.id, bypass=True):
            assert await _recent_tasks(tenant.id) == []
        assert len(await _recent_tasks(tenant.id)) == 3
    with workspace.scope(1):
        assert await _recent_tasks(tenant.id) == []
        assert await _recent_tasks(other.id) == []
    with workspace.scope(grants=set()):
        assert await _recent_tasks(tenant.id) == []


async def test_dashboard_schedule_gate_uses_canonical_permission():
    from types import SimpleNamespace

    for resource, expected in (("agenttask", False), ("plannertask", True)):
        perms = SimpleNamespace(can=lambda model, action: model == resource and action == "view")
        assert _offers(perms)["tasks"] is expected


async def test_calendar_month_and_home_read_only_visible_schedule_metadata(workspace):
    tenant = workspace.tenants[0]
    # The local November boundaries in Europe/Moscow are on different UTC dates.
    start = datetime(2026, 10, 31, 21, tzinfo=timezone.utc)
    end = datetime(2026, 11, 30, 21, tzinfo=timezone.utc)
    tick = timedelta(microseconds=1)
    moments = (end, start, start - tick, end - tick, start)
    tasks = [await _task(workspace, 0, f"Month boundary {i}") for i in range(len(moments))]
    for task, due in zip(tasks, moments):
        await _record(task, workspace.user, completions=[], scheduled=True)
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(TaskTrigger)
                .where(TaskTrigger.tenant_id == tenant.id, TaskTrigger.task_id == task.id)
                .values(enabled=True, next_due_at=due)
            )

    # Observe the real queries without recording SQL text, values or task titles.
    tables = set()

    def trace(conn, cursor, statement, parameters, context, many):
        tables.update(re.findall(r"\b(?:agent_tasks|agent_task_sources|sources|task_triggers)\b", statement.lower()))

    event.listen(async_engine.sync_engine, "before_cursor_execute", trace)
    try:
        with workspace.scope(grants={("agenttask", ActionType.VIEW)}):
            denied = await calendar_view(year=2026, month=11)
            assert {p["kind"]: p["status"] for p in denied["providers"]} == {"planner": "denied", "event": "denied"}
            assert not tables
        with workspace.scope(grants={("plannertask", ActionType.VIEW)}):
            home = await _recent_tasks(tenant.id)
            assert [item["id"] for item in home] == [tasks[i].id for i in (2, 1, 4)]
            assert tables == {"task_triggers"}
            tables.clear()
            month = await calendar_view(year=2026, month=11, timezone_name="Europe/Moscow")
            planner = next(p for p in month["providers"] if p["kind"] == "planner")
            assert planner["pending_status"] == "available"
            runs = [row["canonical_task_id"] for row in planner["items"] if row["kind"] == "run"]
            assert runs == [tasks[i].id for i in (1, 4, 3)]
            assert tables == {"task_triggers"}
            async with async_session_maker() as db:
                page = await scheduled_in_range(
                    db, (tenant.id, workspace.user.id, "owner"), start_utc=start, end_utc=end, limit=2
                )
                assert [row["task_id"] for row in page] == runs[:2]
    finally:
        event.remove(async_engine.sync_engine, "before_cursor_execute", trace)
