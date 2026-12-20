"""Signed, read-only ASGI probes across loss and restoration of the old schedule tables."""

import json
import re
from datetime import datetime, timezone

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, update

from app.core.config import settings
from app.core.database import async_engine, async_session_maker
from app.core.hashing import get_password_hash
from app.main import create_application
from app.models import User
from app.models.planner import TaskTrigger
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
    password = "disposable-t101-home-check"
    async with async_session_maker() as db, db.begin():
        await db.execute(update(User).where(User.id == actor.id).values(hashed_password=get_password_hash(password)))
        await db.execute(
            update(TaskTrigger)
            .where(TaskTrigger.tenant_id == tenant.id, TaskTrigger.task_id == task.id)
            .values(enabled=True, next_due_at=datetime.now(timezone.utc))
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

        async def probe():
            legacy = []

            def trace(conn, cursor, statement, parameters, context, many):
                if re.search(r"\b(agent_tasks|agent_task_sources)\b", statement, re.I):
                    legacy.append(True)

            event.listen(async_engine.sync_engine, "before_cursor_execute", trace)
            try:
                home = await client.get("/web/")
                main = await client.get("/web/chat")
                chat = await client.get("/web/chat", params={"conversation": f"task:{task.id}"})
            finally:
                event.remove(async_engine.sync_engine, "before_cursor_execute", trace)
            row = f'[data-today-item="plan:task:{tenant.id}:{task.id}"]'
            count = len(BeautifulSoup(home.text, "html.parser").select(row))
            match = re.search(r"window.__chatConversation = (.+);", chat.text)
            target = json.loads(match[1]) if match else {}
            return (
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
        assert [before, during, after] == [(200, 200, 200, 1, True, 0)] * 3
