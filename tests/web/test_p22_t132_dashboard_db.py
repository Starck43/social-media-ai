"""Authenticated Chromium -> actual ASGI routes -> isolated PostgreSQL. Never start workers or real connections."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from app.core.database import async_session_maker
from app.core.hashing import get_password_hash
from app.main import create_application
from app.models import AgentScenario, TenantUser, User
from app.models.planner import Task, TaskTrigger
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from tests.jobs.test_p22_t03_execution_plan_db import workspace  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def login(client, user, password):
    client.cookies.clear()  # real fresh signed session, not a GET /login by an already authenticated visitor
    login_page = await client.get("/web/login")
    csrf = BeautifulSoup(login_page.text, "html.parser").select_one('input[name="_csrf"]')["value"]
    response = await client.post("/web/login", data={"username": user.username, "password": password, "_csrf": csrf})
    assert response.status_code in {302, 303}
    landing = await client.get("/web/")
    assert landing.status_code == 200
    return BeautifulSoup(landing.text, "html.parser").select_one('input[name="_csrf"]')["value"]


async def test_signed_browser_two_workspaces_dialog_persistence_revocation(workspace):
    from playwright.async_api import async_playwright, expect

    from tests.tasks.test_p22_t71_web_contracts import web_plan
    from tests.web.test_p22_t132_feed_db import _record, _task

    require_isolated_schema()
    user = workspace.user
    t1, t2 = workspace.tenants
    now = datetime.now(timezone.utc)
    async with async_session_maker() as db, db.begin():
        scenario = AgentScenario(
            tenant_id=t1.id, name="Fixture reviewed brief", base_prompt="Fixture review only", task_type="general"
        )
        db.add(scenario)
        await db.flush()
        scenario_id = scenario.id
    with workspace.scope(0):
        ready = await task_service.create(
            CreateTask(title="Fixture prepared work", priority="critical", visibility="workspace")
        )
        plan = web_plan()
        plan["dry_run"] = True  # no transport, generation or payer in this fixture
        next(step for step in plan["steps"] if step["operation"] == "web.analyze")["scenario_id"] = scenario_id
        await execution_plan_service.publish(ready.id, ready.version, json.dumps(plan))
        due = await task_service.create(
            CreateTask(
                title="Fixture Today · close this item",
                priority="critical",
                due_at=now - timedelta(hours=3),
                visibility="workspace",
            )
        )
        paused = await task_service.create(
            CreateTask(title="Fixture Today · defer me", priority="high", visibility="workspace")
        )
        old_done = [
            await task_service.create(CreateTask(title=f"Fixture closed item {i}", visibility="workspace"))
            for i in range(6)
        ]
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(Task)
            .where(Task.tenant_id == t1.id, Task.id.in_([t.id for t in old_done]))
            .values(status="done", completed_at=now - timedelta(minutes=10))
        )
    with workspace.scope(1):
        foreign = await task_service.create(
            CreateTask(
                title="Fixture Studio · deadline",
                priority="high",
                due_at=now - timedelta(hours=6),
                visibility="workspace",
            )
        )
    ontime = await _task(workspace, 0, "Fixture live task result")
    other = await _task(workspace, 1, "Fixture other workspace result")
    r1 = await _record(ontime, user, completions=[("done", "done", now - timedelta(hours=1))])
    r2 = await _record(other, user, completions=[("done", "done", now - timedelta(hours=2))], scheduled=True)
    # Two separate, completed runs of the same now-recurring task; this is deliberately a task-wide result dialog.
    same_task_newer = await _record(
        ontime, user, completions=[("done", "done", now - timedelta(minutes=20))], scheduled=True
    )

    ended = await _task(workspace, 0, "Fixture ended recurring series")
    ended_run = await _record(ended, user, completions=[("done", "done", now - timedelta(minutes=45))], scheduled=True)
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(TaskTrigger)
            .where(TaskTrigger.task_id == ended.id, TaskTrigger.tenant_id == t1.id)
            .values(enabled=False)
        )
    pw = "only-this-disposable-t132-login"
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(User)
            .where(User.id.in_([user.id, workspace.other_user.id]))
            .values(hashed_password=get_password_hash(pw))
        )
    app = create_application()
    base = "https://today.invalid"
    async with AsyncClient(transport=ASGITransport(app=app), base_url=base, follow_redirects=False) as client:
        await login(client, user, pw)
        page0 = await client.get("/web/")
        assert page0.status_code == 200
        selector = BeautifulSoup(page0.text, "html.parser")
        csrf = selector.select_one('input[name="_csrf"]')["value"]
        selected = await client.post("/web/workspaces/select", data={"_csrf": csrf, "tenant_id": t1.id})
        assert selected.status_code in {302, 303}
        reqs = []

        async def bridge(route):
            req = route.request
            parts = urlsplit(req.url)
            # All same-origin requests, not selected helpers, go into the real application.
            if parts.netloc != "today.invalid":
                await route.abort()
                return
            path = parts.path + ("?" + parts.query if parts.query else "")
            # The authenticated AsyncClient owns its signed session, including mutations and redirects.
            headers = {
                k: v
                for k, v in (await req.all_headers()).items()
                if k.lower() not in {"host", "cookie", "content-length", "accept-encoding"}
            }
            response = await client.request(req.method, path, headers=headers, content=req.post_data_buffer)
            reqs.append((req.method, parts.path, response.status_code))
            rh = {
                k: v
                for k, v in response.headers.items()
                if k.lower() not in {"set-cookie", "content-length", "content-encoding", "transfer-encoding"}
            }
            await route.fulfill(status=response.status_code, headers=rh, body=response.content)

        async with async_playwright() as p:
            browser = await p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
            pg = await browser.new_page(viewport={"width": 1440, "height": 900})
            try:
                await pg.route("**/*", bridge)
                await pg.goto(base + "/web/")
                await expect(pg.locator("[data-today-workspace]")).to_have_attribute("data-workspace-id", str(t1.id))
                await expect(
                    pg.locator(f'[data-agenda-group="overdue"] [data-today-complete="{due.id}"]')
                ).to_be_visible()
                await expect(pg.locator(f'[data-fresh-run="{r2}"]')).to_contain_text(other.title)
                await expect(pg.locator(f'form[action="/web/today/tasks/{t2.id}/{foreign.id}/open"]')).to_be_visible()
                await expect(pg.locator(f'[data-fresh-run="{ended_run}"]')).to_contain_text(ended.title)
                await expect(
                    pg.locator(f'[data-agenda-group] [data-today-item="plan:task:{t1.id}:{ended.id}"]')
                ).to_have_count(0)
                await expect(
                    pg.locator(f'a[data-today-delegate][href="/web/tasks/{ready.id}?tab=agent"]')
                ).to_be_visible()
                await expect(
                    pg.locator(f'a[data-today-delegate][href="/web/tasks/{paused.id}?tab=agent"]')
                ).to_have_count(0)
                dock = pg.locator("[data-dock-context-data]")
                if await dock.count():
                    assert other.title not in (await dock.text_content()) and foreign.title not in (
                        await dock.text_content()
                    )
                # Actual routed page, theme script and reference-bearing rows in all four layouts.
                for w, h in [(1440, 900), (390, 844)]:
                    await pg.set_viewport_size({"width": w, "height": h})
                    for theme in ("dark", "light"):
                        await pg.evaluate("(mode) => window.AppTheme.setMode(mode)", theme)
                        assert await pg.locator("html").evaluate("(el) => el.dataset.themePreference") == theme
                        await expect(pg.locator('[data-today-section="brief"]')).to_be_visible()
                        await expect(pg.locator(f'[data-fresh-run="{ended_run}"]')).to_be_visible()
                        assert await pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
                await pg.set_viewport_size({"width": 1440, "height": 900})
                assert not [(m, path) for m, path, _ in reqs if m == "POST"]
                row = pg.locator(f'[data-today-item="plan:task:{t1.id}:{paused.id}"]')
                await row.locator("button[value=snooze]").click()
                await expect(
                    pg.locator(f'[data-agenda-group="snoozed"] [data-today-item="plan:task:{t1.id}:{paused.id}"]')
                ).to_be_visible()
                # Reload and new login (new cookie) must preserve this user's snooze/unread independently.
                await pg.reload()
                await expect(pg.locator(f'[data-fresh-run="{r1}"]')).to_be_visible()
                old_row = pg.locator(f'[data-fresh-run="{r1}"]')
                new_row = pg.locator(f'[data-fresh-run="{same_task_newer}"]')
                await expect(new_row).to_be_visible()
                await expect(old_row.get_by_role("link", name="Все результаты задачи")).to_have_attribute(
                    "href", f"/web/tasks/{ontime.id}/results"
                )
                await old_row.get_by_role("link", name="Все результаты задачи").click()
                await expect(pg.locator("#task-results-modal [data-task-results-view]")).to_be_visible()
                await pg.keyboard.press("Escape")
                await expect(old_row).to_be_visible()
                await expect(new_row).to_be_visible()
                assert not [(m, path) for m, path, _ in reqs if m == "POST" and path.endswith("/seen")]
                await old_row.get_by_role("button", name=f"Пометить запуск #{r1} просмотренным").click()
                await expect(pg.locator(f'[data-fresh-run="{r1}"]')).to_have_count(0)
                await expect(new_row).to_be_visible()
                async with async_session_maker() as db:
                    assert (
                        await db.scalar(select(Task.status).where(Task.tenant_id == t1.id, Task.id == ontime.id))
                        == "todo"
                    )
                csrf = await login(client, user, pw)
                selected_again = await client.post("/web/workspaces/select", data={"_csrf": csrf, "tenant_id": t1.id})
                assert selected_again.status_code in {302, 303}
                await pg.reload()
                await expect(pg.locator(f'[data-fresh-run="{r1}"]')).to_have_count(0)
                await expect(
                    pg.locator(f'[data-agenda-group="snoozed"] [data-today-item="plan:task:{t1.id}:{paused.id}"]')
                ).to_be_visible()
                ctl = pg.locator(f'[data-today-complete="{due.id}"]')
                await ctl.click()
                await pg.locator("#today-complete-dialog").get_by_role("button", name="Отмена").click()
                await expect(ctl).to_be_visible()
                await ctl.click()
                await pg.locator("#today-complete-dialog").get_by_role("button", name="Закрыть задачу").click()
                await expect(ctl).to_have_count(0)
                await pg.locator(".today-completed > summary").click()
                await expect(
                    pg.locator(f'[data-agenda-group="completed"] [data-today-item="plan:task:{t1.id}:{due.id}"]')
                ).to_be_visible()
                async with async_session_maker() as db, db.begin():
                    assert (
                        await db.scalar(select(Task.status).where(Task.id == due.id, Task.tenant_id == t1.id)) == "done"
                    )
                    assert (
                        await db.scalar(select(Task.status).where(Task.id == paused.id, Task.tenant_id == t1.id))
                        == "todo"
                    )
                    await db.execute(
                        update(AgentScenario)
                        .where(AgentScenario.id == scenario_id, AgentScenario.tenant_id == t1.id)
                        .values(is_active=False)
                    )
                    await db.execute(
                        update(TenantUser)
                        .where(TenantUser.user_id == user.id, TenantUser.tenant_id == t2.id)
                        .values(is_active=False)
                    )
                await pg.set_viewport_size({"width": 390, "height": 844})
                await pg.emulate_media(color_scheme="dark")
                await pg.reload()
                await expect(pg.locator(f'[data-fresh-run="{r2}"]')).to_have_count(0)
                await expect(
                    pg.locator(f'a[data-today-delegate][href="/web/tasks/{ready.id}?tab=agent"]')
                ).to_have_count(0)
                assert other.title not in (await pg.content()) and foreign.title not in (await pg.content())
                after = await client.post(f"/web/today/tasks/{t2.id}/{foreign.id}/open", data={"_csrf": csrf})
                assert after.status_code == 404
                # Invalid CSRF cannot close the task. Reader cannot perform the stale owner's mutation.
                assert (
                    await client.post(
                        f"/web/tasks/{paused.id}/complete", data={"expected_version": 1, "_csrf": "invalid"}
                    )
                ).status_code == 403
                csrf = await login(client, workspace.other_user, pw)
                await pg.reload()
                await expect(pg.locator(f'[data-today-complete="{paused.id}"]')).to_have_count(0)
                denied = await client.post(
                    f"/web/tasks/{paused.id}/complete", data={"expected_version": 1, "_csrf": csrf}
                )
                assert denied.status_code in {403, 404}
            finally:
                await browser.close()
