"""Authenticated Chromium -> actual ASGI routes -> isolated PostgreSQL. Never start workers or real connections."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
import uvicorn
from bs4 import BeautifulSoup
from sqlalchemy import select, update

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.hashing import get_password_hash
from app.main import create_application
from app.models import AgentScenario, Tenant, TenantUser, User, WorkspaceRole
from app.models.planner import Task, TaskRun, TaskTrigger, today_result_reads, today_task_dispositions
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from tests.jobs.test_p22_t03_execution_plan_db import vk_sources, workspace  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


def _same_workspace_day(now, tenant, *, hour=12):
    """Keep due fixtures inside the workspace's local day even near midnight."""
    zone = ZoneInfo(getattr(tenant, "timezone", None) or "Europe/Moscow")
    return now.astimezone(zone).replace(hour=hour, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


async def test_same_workspace_day_fixture_stays_on_local_date_near_midnight():
    from types import SimpleNamespace

    tenant = SimpleNamespace(timezone="Europe/Moscow")
    near_midnight = datetime(2026, 12, 20, 21, 30, tzinfo=timezone.utc)  # 00:30 Dec 21 in Moscow
    local_near = near_midnight.astimezone(ZoneInfo("Europe/Moscow"))
    due = _same_workspace_day(near_midnight, tenant)
    local_due = due.astimezone(ZoneInfo("Europe/Moscow"))
    assert local_near.date() == local_due.date() == local_due.date()
    assert local_due.hour == 12 and local_due.date() == local_near.date()


@asynccontextmanager
async def local_http(app):
    # Native form redirects are not delivered to Playwright route.fulfill handlers.
    # Use a real, private loopback listener only in the disposable test environment.
    # Disabling lifespan prevents worker, scheduler or provider startup.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        address, port = listener.getsockname()
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False, log_config=None))
        running = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if running.done():
                        await running
                        raise RuntimeError("private test HTTP server exited before accepting requests")
                    await asyncio.sleep(0.02)
            yield f"http://{address}:{port}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(running, timeout=10)


def observe_http(app, responses):
    """Record actual ASGI replies without changing requests or logging their contents."""

    async def observed(scope, receive, send):
        async def trace(message):
            if scope["type"] == "http" and message["type"] == "http.response.start":
                raw_location = next((v for k, v in message.get("headers", ()) if k.lower() == b"location"), b"")
                # The path only; no query, body, cookie, or authorization header.
                location = urlsplit(raw_location.decode("latin-1")).path
                responses.append((scope["method"], scope["path"], message["status"], location))
            await send(message)

        await app(scope, receive, trace)

    return observed


async def login(context, user, password):
    # Keep browser cookies: the account-bound last-workspace cookie must survive real logout/login.
    client = context.request
    login_page = await client.get("/web/login", max_redirects=0)
    assert login_page.status == 200
    csrf = BeautifulSoup(await login_page.text(), "html.parser").select_one('input[name="_csrf"]')["value"]
    response = await client.post(
        "/web/login", form={"username": user.username, "password": password, "_csrf": csrf}, max_redirects=0
    )
    assert response.status in {302, 303}
    landing = await client.get("/web/", max_redirects=0)
    assert landing.status == 200
    return BeautifulSoup(await landing.text(), "html.parser").select_one('input[name="_csrf"]')["value"]


async def submit_from_page(page, button, path):
    async with page.expect_response(lambda r: r.request.method == "POST" and urlsplit(r.url).path == path) as response:
        await button.click()
    r = await response.value
    assert r.status == 303, (path, r.status)
    return urlsplit(r.headers["location"])


async def test_other_workspaces_order_timed_and_all_day_by_effective_deadline(workspace):
    from app.services.workspace.today_agenda import other_workspace_priorities
    from tests.web.test_p22_t132_feed_db import _request

    require_isolated_schema()
    home, timed_space = workspace.tenants
    user = workspace.user
    tag = f"{home.slug}-rank"
    async with async_session_maker() as db, db.begin():
        day_space = Tenant(name=tag, slug=tag, timezone="Europe/Kirov", plan_holder_user_id=user.id)
        db.add(day_space)
        await db.flush()
        role = await db.scalar(
            select(TenantUser.role_id).where(TenantUser.tenant_id == home.id, TenantUser.user_id == user.id)
        )
        db.add(
            TenantUser(
                tenant_id=day_space.id,
                user_id=user.id,
                channel="web",
                external_user_id=str(user.id),
                role_id=role,
                is_active=True,
            )
        )
    workspace.tenants.append(day_space)  # Shared fixture owns teardown of the extra workspace.
    now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    with workspace.scope(1):
        earlier = await task_service.create(
            CreateTask(title="Timed before midnight in Kirov", priority="high", due_at=now.replace(hour=20, minute=30))
        )
        later = await task_service.create(
            CreateTask(title="Timed after midnight in Kirov", priority="high", due_at=now.replace(hour=21, minute=30))
        )
        undated = await task_service.create(CreateTask(title="No deadline", priority="high"))
    with workspace.scope(2):
        day = await task_service.create(
            CreateTask(title="All day in Kirov", priority="high", due_date=now.date(), timezone="Europe/Kirov")
        )
    with workspace.scope():
        result = await other_workspace_priorities(_request(user, home.id), now=now)
    assert not result["partial"]
    assert [(row["workspace_id"], row["task_id"]) for row in result["items"]] == [
        (timed_space.id, earlier.id),
        (day_space.id, day.id),  # Dec 21 00:00 +03 is Dec 20 21:00 UTC.
        (timed_space.id, later.id),
        (timed_space.id, undated.id),
    ]


async def test_signed_browser_two_workspaces_dialog_persistence_revocation(workspace, monkeypatch):
    from playwright.async_api import async_playwright, expect

    from tests.tasks.test_p22_t71_web_contracts import web_plan
    from tests.web.test_p22_t132_feed_db import _record, _task

    require_isolated_schema()
    user = workspace.user
    t1, t2 = workspace.tenants
    now = datetime.now(timezone.utc)
    same_day = _same_workspace_day(now, t1)
    async with async_session_maker() as db, db.begin():
        scenario = AgentScenario(
            tenant_id=t1.id, name="Fixture reviewed brief", base_prompt="Fixture review only", task_type="general"
        )
        db.add(scenario)
        await db.flush()
        scenario_id = scenario.id
    with workspace.scope(0):
        ready = await task_service.create(
            CreateTask(
                title="Fixture prepared work",
                priority="critical",
                due_at=same_day,
                visibility="workspace",
            )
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
            CreateTask(
                title="Fixture Today · defer me",
                priority="high",
                due_at=same_day,
                visibility="workspace",
            )
        )
        old_done = [
            await task_service.create(CreateTask(title=f"Fixture closed item {i}", visibility="workspace"))
            for i in range(6)
        ]
        paused_only = [
            await task_service.create(
                CreateTask(
                    title=f"Fixture pause-only high {i}",
                    priority="critical",
                    due_at=now + timedelta(days=2),
                    visibility="workspace",
                )
            )
            for i in range(11)
        ]
    paused_only_ids = [task.id for task in paused_only]
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(Task)
            .where(Task.tenant_id == t1.id, Task.id.in_([t.id for t in old_done]))
            .values(status="done", completed_at=now - timedelta(minutes=10))
        )
        await db.execute(
            update(Task).where(Task.tenant_id == t1.id, Task.id.in_(paused_only_ids)).values(paused_at=now)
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
    r1 = await _record(
        ontime,
        user,
        completions=[("done", "done", now - timedelta(hours=1))],
        refs=[{"kind": "web_analysis", "summary": "Fixture LOCAL result Alpha selected run"}],
    )
    r2 = await _record(
        other,
        user,
        completions=[("done", "done", now - timedelta(hours=2))],
        scheduled=True,
        refs=[{"kind": "web_analysis", "summary": "Fixture FOREIGN result Beta selected run"}],
    )
    # Two separate, completed runs of the same now-recurring task; this is deliberately a task-wide result dialog.
    same_task_newer = await _record(
        ontime,
        user,
        completions=[("done", "done", now - timedelta(minutes=20))],
        scheduled=True,
        refs=[{"kind": "web_analysis", "summary": "Fixture NEWER result Gamma sibling run"}],
    )

    ended = await _task(workspace, 0, "Fixture ended recurring series")
    ended_run = await _record(
        ended,
        user,
        completions=[("done", "done", now - timedelta(minutes=45))],
        scheduled=True,
        refs=[{"kind": "web_analysis", "summary": "Fixture ENDED result Delta ended run"}],
    )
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
    # Use signed SessionMiddleware cookies on the test-only HTTP listener.
    # This setting only applies while the test application assembles its middleware.
    with monkeypatch.context() as m:
        m.setattr(settings, "ENVIRONMENT", "development")
        app = create_application()
    server_responses = []
    async with local_http(observe_http(app, server_responses)) as base:
        reqs = []

        async with async_playwright() as p:
            browser = await p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
            context = await browser.new_context(
                base_url=base, viewport={"width": 1440, "height": 900}, service_workers="block"
            )
            pg = await context.new_page()
            # Block all browser fetches except the fixture listener; do not fulfill
            # or intercept its same-origin 303/GET hops as simulated network responses.
            await context.route(re.compile(r"^(?!" + re.escape(base) + r"(?:/|$))"), lambda route: route.abort())
            pg.on("response", lambda r: reqs.append((r.request.method, urlsplit(r.url).path, r.status)))
            client = context.request
            try:
                csrf = await login(context, user, pw)
                selected = await client.post(
                    "/web/workspaces/select", form={"_csrf": csrf, "tenant_id": t1.id}, max_redirects=0
                )
                assert selected.status in {302, 303}
                await pg.goto(base + "/web/")
                await expect(pg.locator("[data-today-workspace]")).to_have_attribute("data-workspace-id", str(t1.id))
                await pg.locator(f'[data-today-manage="{ready.id}"]').click()
                editor_dlg = pg.locator("dialog[data-unified-editor-dialog]")
                await expect(editor_dlg).to_be_visible()
                manage_frame = pg.frame_locator("dialog[data-unified-editor-dialog] iframe")
                await expect(manage_frame.locator(f'[data-task-card="{ready.id}"]')).to_be_visible()
                await expect(manage_frame.locator("#task-editor-manage")).to_contain_text(
                    "Результаты и история запусков"
                )
                await pg.keyboard.press("Escape")
                await expect(editor_dlg).not_to_be_visible()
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
                    pg.locator(f'a[data-today-delegate][href="/web/chat?conversation=task:{ready.id}"]')
                ).to_be_visible()
                await expect(
                    pg.locator(f'a[data-today-delegate][href="/web/chat?conversation=task:{paused.id}"]')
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
                foreign_result_path = f"/web/today/tasks/{t2.id}/{other.id}/open"
                wrong_run = await client.post(
                    foreign_result_path, form={"_csrf": csrf, "destination": "results", "run_id": r1}, max_redirects=0
                )
                assert wrong_run.status == 404
                location = await submit_from_page(
                    pg,
                    pg.locator(f'[data-fresh-run="{r2}"]').get_by_role("button", name=other.title, exact=False),
                    foreign_result_path,
                )
                assert location.path == f"/web/tasks/{other.id}/results"
                assert parse_qs(location.query) == {"run_id": [str(r2)]}
                foreign_view = pg.locator(f'[data-task-results-view][data-results-task-id="{other.id}"]')
                await expect(foreign_view).to_be_visible()
                await expect(foreign_view).to_have_attribute("data-results-selected-run", str(r2))
                await expect(foreign_view).to_contain_text("Fixture FOREIGN result Beta selected run")
                await expect(foreign_view).not_to_contain_text("Fixture LOCAL result Alpha selected run")
                await expect(foreign_view).not_to_contain_text("Fixture NEWER result Gamma sibling run")
                await expect(foreign_view).not_to_contain_text("Fixture ENDED result Delta ended run")
                await expect(foreign_view).to_have_attribute("data-results-ack-state", "done")
                assert [(m, path) for m, path, _ in reqs if m == "POST" and path.endswith("/seen")] == [
                    ("POST", f"/web/today/results/{t2.id}/{r2}/seen")
                ]
                async with async_session_maker() as db:
                    assert (
                        await db.scalar(
                            select(today_result_reads.c.run_id).where(
                                today_result_reads.c.tenant_id == t2.id,
                                today_result_reads.c.user_id == user.id,
                                today_result_reads.c.run_id == r2,
                            )
                        )
                        == r2
                    )
                selected_again = await client.post(
                    "/web/workspaces/select", form={"_csrf": csrf, "tenant_id": t1.id}, max_redirects=0
                )
                assert selected_again.status in {302, 303}
                await pg.goto("/web/?scope=team&show_dismissed=1")
                snooze_resp = await client.post(
                    "/web/today/item-state",
                    form={
                        "_csrf": csrf,
                        "item_key": f"plan:task:{t1.id}:{paused.id}",
                        "operation": "snooze",
                        "scope": "team",
                        "show_dismissed": "1",
                    },
                    max_redirects=0,
                )
                assert snooze_resp.status == 303
                location = urlsplit(snooze_resp.headers["location"])
                assert location.path == "/web/"
                assert parse_qs(location.query) == {"scope": ["team"], "show_dismissed": ["1"]}
                assert (await pg.goto(snooze_resp.headers["location"])).status == 200
                async with async_session_maker() as db:
                    state = today_task_dispositions.c
                    saved = (
                        await db.execute(
                            select(state.snoozed_until, state.dismissed, state.seen_at).where(
                                state.tenant_id == t1.id, state.user_id == user.id, state.task_id == paused.id
                            )
                        )
                    ).one()
                    assert (
                        datetime.now(timezone.utc)
                        < saved.snoozed_until
                        <= datetime.now(timezone.utc) + timedelta(hours=4)
                    )
                    assert saved.dismissed is False and saved.seen_at is None
                await expect(
                    pg.locator(f'[data-agenda-group="today"] [data-today-item="plan:task:{t1.id}:{paused.id}"]')
                ).to_have_count(0)
                snoozed_row = pg.locator(
                    f'[data-today-hidden-tasks="snoozed"] [data-agenda-group="snoozed"] '
                    f'[data-today-item="plan:task:{t1.id}:{paused.id}"]'
                )
                await expect(snoozed_row).to_be_visible()
                await expect(snoozed_row.get_by_role("button", name=f"Вернуть: {paused.title}")).to_be_visible()
                await expect(pg.locator("[data-today-restore-form]")).to_have_count(1)
                assert (
                    await pg.locator(
                        '[data-today-restore-form] button[aria-label^="Вернуть: Fixture pause-only"]'
                    ).count()
                    == 0
                )
                # Reload and new login (new cookie) must preserve this user's snooze/unread independently.
                await pg.reload()
                await expect(pg.locator(f'[data-fresh-run="{r1}"]')).to_be_visible()
                old_row = pg.locator(f'[data-fresh-run="{r1}"]')
                new_row = pg.locator(f'[data-fresh-run="{same_task_newer}"]')
                await expect(new_row).to_be_visible()
                old_link = old_row.get_by_role("link", name=ontime.title)
                await expect(old_link).to_have_attribute("href", f"/web/tasks/{ontime.id}/results?run_id={r1}")
                await expect(old_link).to_have_attribute("data-task-results-run-id", str(r1))
                await expect(old_link).to_have_attribute("data-task-results-workspace-id", str(t1.id))
                await old_link.click()
                await expect(pg.locator("#task-results-modal [data-task-results-view]")).to_be_visible()
                local_view = pg.locator("#task-results-modal [data-task-results-view][data-results-selected-run]")
                await expect(local_view).to_have_attribute("data-results-selected-run", str(r1))
                await expect(local_view).to_contain_text("Fixture LOCAL result Alpha selected run")
                await expect(local_view).not_to_contain_text("Fixture NEWER result Gamma sibling run")
                await expect(local_view).not_to_contain_text("Fixture FOREIGN result Beta selected run")
                await expect(old_row).to_have_count(0)
                await expect(new_row).to_be_visible()
                assert [(m, path) for m, path, _ in reqs if m == "POST" and path.endswith("/seen")] == [
                    ("POST", f"/web/today/results/{t2.id}/{r2}/seen"),
                    ("POST", f"/web/today/results/{t1.id}/{r1}/seen"),
                ]
                async with async_session_maker() as db:
                    assert (
                        await db.scalar(
                            select(today_result_reads.c.run_id).where(
                                today_result_reads.c.tenant_id == t1.id,
                                today_result_reads.c.user_id == user.id,
                                today_result_reads.c.run_id == r1,
                            )
                        )
                        == r1
                    )
                    assert (
                        await db.scalar(select(Task.status).where(Task.tenant_id == t1.id, Task.id == ontime.id))
                        == "todo"
                    )
                await pg.keyboard.press("Escape")
                await pg.reload()
                await expect(pg.locator(f'[data-fresh-run="{r1}"]')).to_have_count(0)
                await expect(pg.locator(f'[data-fresh-run="{same_task_newer}"]')).to_be_visible()
                # Switch to the non-default workspace, retain cookies across logout/login and
                # verify the fresh landing page restores t2 without any manual reselect.
                to_second = await client.post(
                    "/web/workspaces/select", form={"_csrf": csrf, "tenant_id": t2.id}, max_redirects=0
                )
                assert to_second.status == 302
                assert to_second.headers.get("cache-control") == "private, no-store"
                cookies = (await client.storage_state())["cookies"]
                remembered = next(c for c in cookies if c["name"] == "web_last_workspace")
                assert remembered["value"] == f"{user.id}:{t2.id}"
                logged_out = await client.post("/web/logout", form={"_csrf": csrf}, max_redirects=0)
                assert logged_out.status == 302
                assert logged_out.headers.get("cache-control") == "private, no-store"
                cookies = (await client.storage_state())["cookies"]
                remembered = next(c for c in cookies if c["name"] == "web_last_workspace")
                assert remembered["value"] == f"{user.id}:{t2.id}"
                csrf = await login(context, user, pw)
                fresh_landing = await client.get("/web/", max_redirects=0)
                assert fresh_landing.status == 200
                assert fresh_landing.headers.get("cache-control") == "private, no-store"
                landing_dom = BeautifulSoup(await fresh_landing.text(), "html.parser")
                assert landing_dom.select_one("[data-today-workspace]")["data-workspace-id"] == str(t2.id)
                back_to_first = await client.post(
                    "/web/workspaces/select", form={"_csrf": csrf, "tenant_id": t1.id}, max_redirects=0
                )
                assert back_to_first.status == 302
                assert back_to_first.headers.get("cache-control") == "private, no-store"
                cookies = (await client.storage_state())["cookies"]
                remembered = next(c for c in cookies if c["name"] == "web_last_workspace")
                assert remembered["value"] == f"{user.id}:{t1.id}"
                assert (await pg.goto("/web/?scope=team&show_dismissed=1")).status == 200
                await pg.reload()
                await expect(pg.locator(f'[data-fresh-run="{r1}"]')).to_have_count(0)
                await expect(
                    pg.locator(f'[data-agenda-group="today"] [data-today-item="plan:task:{t1.id}:{paused.id}"]')
                ).to_have_count(0)
                snoozed_row = pg.locator(
                    f'[data-today-hidden-tasks="snoozed"] [data-agenda-group="snoozed"] '
                    f'[data-today-item="plan:task:{t1.id}:{paused.id}"]'
                )
                await expect(snoozed_row).to_be_visible()
                async with async_session_maker() as db:
                    reads_before_restore = set(
                        await db.scalars(
                            select(today_result_reads.c.run_id).where(
                                today_result_reads.c.tenant_id == t1.id,
                                today_result_reads.c.user_id == user.id,
                            )
                        )
                    )
                    assert (
                        await db.scalar(select(Task.status).where(Task.tenant_id == t1.id, Task.id == paused.id))
                        == "todo"
                    )
                async with pg.expect_navigation(wait_until="domcontentloaded"):
                    await snoozed_row.get_by_role("button", name=f"Вернуть: {paused.title}").click()
                await expect(
                    pg.locator(f'[data-agenda-group="today"] [data-today-item="plan:task:{t1.id}:{paused.id}"]')
                ).to_be_visible()
                await expect(pg.locator('[data-today-hidden-tasks="snoozed"]')).to_have_count(0)
                async with async_session_maker() as db:
                    state = today_task_dispositions.c
                    restored_state = (
                        await db.execute(
                            select(state.snoozed_until, state.dismissed).where(
                                state.tenant_id == t1.id, state.user_id == user.id, state.task_id == paused.id
                            )
                        )
                    ).one()
                    assert restored_state.snoozed_until is None and restored_state.dismissed is False
                    assert (
                        await db.scalar(select(Task.status).where(Task.tenant_id == t1.id, Task.id == paused.id))
                        == "todo"
                    )
                    disposition_users = set(
                        await db.scalars(
                            select(today_task_dispositions.c.user_id).where(
                                today_task_dispositions.c.tenant_id == t1.id,
                                today_task_dispositions.c.task_id == paused.id,
                            )
                        )
                    )
                    assert disposition_users == {user.id}
                    paused_rows = (
                        await db.execute(
                            select(Task.id, Task.paused_at, Task.status).where(
                                Task.tenant_id == t1.id, Task.id.in_(paused_only_ids)
                            )
                        )
                    ).all()
                    assert len(paused_rows) == len(paused_only_ids)
                    assert all(row.paused_at is not None and row.status == "todo" for row in paused_rows)
                    reads_after_restore = set(
                        await db.scalars(
                            select(today_result_reads.c.run_id).where(
                                today_result_reads.c.tenant_id == t1.id,
                                today_result_reads.c.user_id == user.id,
                            )
                        )
                    )
                    assert reads_after_restore == reads_before_restore
                dismiss_resp = await client.post(
                    "/web/today/item-state",
                    form={
                        "_csrf": csrf,
                        "item_key": f"plan:task:{t1.id}:{paused.id}",
                        "operation": "dismiss",
                        "scope": "team",
                        "show_dismissed": "1",
                    },
                    max_redirects=0,
                )
                assert dismiss_resp.status == 303
                location = urlsplit(dismiss_resp.headers["location"])
                assert location.path == "/web/"
                assert parse_qs(location.query) == {"scope": ["team"], "show_dismissed": ["1"]}
                assert (await pg.goto(dismiss_resp.headers["location"])).status == 200
                await expect(
                    pg.locator(f'[data-agenda-group="today"] [data-today-item="plan:task:{t1.id}:{paused.id}"]')
                ).to_have_count(0)
                dismissed_row = pg.locator(
                    f'[data-today-hidden-tasks="dismissed"] [data-agenda-group="dismissed"] '
                    f'[data-today-item="plan:task:{t1.id}:{paused.id}"]'
                )
                await expect(dismissed_row).to_be_visible()
                await expect(dismissed_row.get_by_role("button", name=f"Вернуть: {paused.title}")).to_be_visible()
                async with async_session_maker() as db:
                    state = today_task_dispositions.c
                    dismissed_state = (
                        await db.execute(
                            select(state.snoozed_until, state.dismissed).where(
                                state.tenant_id == t1.id, state.user_id == user.id, state.task_id == paused.id
                            )
                        )
                    ).one()
                    assert dismissed_state.dismissed is True and dismissed_state.snoozed_until is None
                    assert (
                        await db.scalar(select(Task.status).where(Task.tenant_id == t1.id, Task.id == paused.id))
                        == "todo"
                    )
                default_home = await client.get("/web/?scope=team")
                assert default_home.status == 200
                default_home_dom = BeautifulSoup(await default_home.text(), "html.parser")
                toggle_link = default_home_dom.select_one("[data-today-toggle-dismissed]")
                assert toggle_link is not None and "Показать скрытые" in toggle_link.get_text()
                assert (
                    default_home_dom.select_one(
                        f'[data-today-hidden-tasks="dismissed"] [data-today-item="plan:task:{t1.id}:{paused.id}"]'
                    )
                    is None
                )
                import httpx

                async with async_session_maker() as db, db.begin():
                    await db.execute(
                        update(Task)
                        .where(Task.tenant_id == t1.id, Task.id == paused.id)
                        .values(assignee_id=workspace.other_user.id)
                    )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as other_client:
                    other_login = await other_client.get("/web/login")
                    other_csrf = BeautifulSoup(other_login.text, "html.parser").select_one('input[name="_csrf"]')[
                        "value"
                    ]
                    other_logged = await other_client.post(
                        "/web/login",
                        data={"username": workspace.other_user.username, "password": pw, "_csrf": other_csrf},
                        follow_redirects=False,
                    )
                    assert other_logged.status_code == 302
                    other_home = await other_client.get("/web/?scope=team&show_dismissed=1")
                    assert other_home.status_code == 200
                    other_dom = BeautifulSoup(other_home.text, "html.parser")
                    assert (
                        other_dom.select_one(
                            f'[data-agenda-group="today"] [data-today-item="plan:task:{t1.id}:{paused.id}"]'
                        )
                        is not None
                    )
                    assert (
                        other_dom.select_one(
                            f'[data-today-hidden-tasks] [data-today-item="plan:task:{t1.id}:{paused.id}"]'
                        )
                        is None
                    )
                ctl = pg.locator(f'[data-today-complete="{due.id}"]')
                complete_path = f"/web/tasks/{due.id}/complete"
                offset = len(server_responses)
                await ctl.click()
                await pg.locator("#today-complete-dialog").get_by_role("button", name="Отмена").click()
                await expect(ctl).to_be_visible()
                assert not [e for e in server_responses[offset:] if e[0] == "POST"]
                await ctl.click()
                # The client uses fetch(redirect="manual"), so Chromium/Playwright
                # may emit ERR_ABORTED instead of a response event for an actual 303.
                # Assert that response from the real ASGI listener, not the CDP event.
                async with pg.expect_response(
                    lambda r: r.request.method == "GET"
                    and urlsplit(r.url).path == "/web/"
                    and parse_qs(urlsplit(r.url).query) == {"scope": ["team"], "show_dismissed": ["1"]}
                ) as reloaded:
                    await pg.locator("#today-complete-dialog").get_by_role("button", name="Да, подтверждаю").click()
                assert (await reloaded.value).status == 200
                await expect(ctl).to_have_count(0)
                assert [e for e in server_responses[offset:] if e[0] == "POST"] == [
                    ("POST", complete_path, 303, f"/web/tasks/{due.id}")
                ]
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
                active_second = await client.post(
                    "/web/workspaces/select", form={"_csrf": csrf, "tenant_id": t2.id}, max_redirects=0
                )
                assert active_second.status == 302
                assert active_second.headers.get("cache-control") == "private, no-store"
                cookies = (await client.storage_state())["cookies"]
                remembered = next(c for c in cookies if c["name"] == "web_last_workspace")
                assert remembered["value"] == f"{user.id}:{t2.id}"
                # Log out while the preferred workspace is still valid, then revoke it
                # while signed out. Logout must preserve t2; the first authenticated
                # landing after revocation must fall back to real membership t1.
                signed_out_valid = await client.post("/web/logout", form={"_csrf": csrf}, max_redirects=0)
                assert signed_out_valid.status == 302
                assert signed_out_valid.headers.get("cache-control") == "private, no-store"
                cookies = (await client.storage_state())["cookies"]
                remembered = next(c for c in cookies if c["name"] == "web_last_workspace")
                assert remembered["value"] == f"{user.id}:{t2.id}"
                async with async_session_maker() as db, db.begin():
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
                cookies = (await client.storage_state())["cookies"]
                remembered = next(c for c in cookies if c["name"] == "web_last_workspace")
                assert remembered["value"] == f"{user.id}:{t2.id}"
                login_page = await client.get("/web/login", max_redirects=0)
                login_csrf = BeautifulSoup(await login_page.text(), "html.parser").select_one('input[name="_csrf"]')[
                    "value"
                ]
                signed_in = await client.post(
                    "/web/login",
                    form={"username": user.username, "password": pw, "_csrf": login_csrf},
                    max_redirects=0,
                )
                assert signed_in.status == 302
                cookies = (await client.storage_state())["cookies"]
                remembered = next(c for c in cookies if c["name"] == "web_last_workspace")
                assert remembered["value"] == f"{user.id}:{t2.id}"
                fallback_landing = await client.get("/web/", max_redirects=0)
                assert fallback_landing.status == 200
                assert fallback_landing.headers.get("cache-control") == "private, no-store"
                assert "web_last_workspace=" in fallback_landing.headers.get("set-cookie", "")
                fallback_dom = BeautifulSoup(await fallback_landing.text(), "html.parser")
                assert fallback_dom.select_one("[data-today-workspace]")["data-workspace-id"] == str(t1.id)
                csrf = fallback_dom.select_one('input[name="_csrf"]')["value"]
                cookies = (await client.storage_state())["cookies"]
                remembered = next(c for c in cookies if c["name"] == "web_last_workspace")
                assert remembered["value"] == f"{user.id}:{t1.id}"
                await pg.set_viewport_size({"width": 390, "height": 844})
                await pg.emulate_media(color_scheme="dark")
                await pg.reload()
                dismissed_row = pg.locator(
                    f'[data-today-hidden-tasks="dismissed"] [data-agenda-group="dismissed"] '
                    f'[data-today-item="plan:task:{t1.id}:{paused.id}"]'
                )
                await expect(dismissed_row).to_be_visible()
                async with async_session_maker() as db:
                    reads_before_dismissed_restore = set(
                        await db.scalars(
                            select(today_result_reads.c.run_id).where(
                                today_result_reads.c.tenant_id == t1.id,
                                today_result_reads.c.user_id == user.id,
                            )
                        )
                    )
                    assert (
                        await db.scalar(select(Task.status).where(Task.tenant_id == t1.id, Task.id == paused.id))
                        == "todo"
                    )
                async with pg.expect_navigation(wait_until="domcontentloaded"):
                    await dismissed_row.get_by_role("button", name=f"Вернуть: {paused.title}").click()
                await expect(
                    pg.locator(f'[data-agenda-group="today"] [data-today-item="plan:task:{t1.id}:{paused.id}"]')
                ).to_be_visible()
                await expect(pg.locator('[data-today-hidden-tasks="dismissed"]')).to_have_count(0)
                async with async_session_maker() as db:
                    state = today_task_dispositions.c
                    cleared_state = (
                        await db.execute(
                            select(state.snoozed_until, state.dismissed).where(
                                state.tenant_id == t1.id, state.user_id == user.id, state.task_id == paused.id
                            )
                        )
                    ).one()
                    assert cleared_state.snoozed_until is None and cleared_state.dismissed is False
                    assert (
                        await db.scalar(select(Task.status).where(Task.tenant_id == t1.id, Task.id == paused.id))
                        == "todo"
                    )
                    reads_after_dismissed_restore = set(
                        await db.scalars(
                            select(today_result_reads.c.run_id).where(
                                today_result_reads.c.tenant_id == t1.id,
                                today_result_reads.c.user_id == user.id,
                            )
                        )
                    )
                    assert reads_after_dismissed_restore == reads_before_dismissed_restore
                await expect(pg.locator(f'[data-fresh-run="{r2}"]')).to_have_count(0)
                await expect(
                    pg.locator(f'a[data-today-delegate][href="/web/chat?conversation=task:{ready.id}"]')
                ).to_have_count(0)
                assert other.title not in (await pg.content()) and foreign.title not in (await pg.content())
                after = await client.post(
                    f"/web/today/tasks/{t2.id}/{foreign.id}/open", form={"_csrf": csrf}, max_redirects=0
                )
                assert after.status == 404
                # Invalid CSRF cannot close the task. Reader cannot perform the stale owner's mutation.
                assert (
                    await client.post(
                        f"/web/tasks/{paused.id}/complete",
                        form={"expected_version": 1, "_csrf": "invalid"},
                        max_redirects=0,
                    )
                ).status == 403
                async with async_session_maker() as db, db.begin():
                    manager_role_id = await db.scalar(
                        select(WorkspaceRole.id).where(WorkspaceRole.codename == "manager")
                    )
                    await db.execute(
                        update(TenantUser)
                        .where(TenantUser.user_id == workspace.other_user.id, TenantUser.tenant_id == t1.id)
                        .values(role_id=manager_role_id)
                    )
                    await db.execute(
                        update(Task)
                        .where(Task.tenant_id == t1.id, Task.id == paused.id)
                        .values(recurrence_source="legacy_agent")
                    )
                signed_out = await client.post("/web/logout", form={"_csrf": csrf}, max_redirects=0)
                assert signed_out.status == 302
                csrf = await login(context, workspace.other_user, pw)
                other_landing = await client.get("/web/", max_redirects=0)
                assert other_landing.status == 200
                other_dom = BeautifulSoup(await other_landing.text(), "html.parser")
                other_workspace = other_dom.select_one("[data-today-workspace]")
                assert other_workspace is not None
                assert other_workspace["data-workspace-id"] == str(t1.id)
                assert other_workspace["data-user-id"] == str(workspace.other_user.id)
                readonly_page = await pg.goto(base + f"/web/tasks/{paused.id}/results")
                assert readonly_page is not None and readonly_page.status == 200
                await expect(pg.locator("[data-task-results-view]")).to_be_visible()
                await expect(pg.get_by_role("link", name="Изменить задачу")).to_have_count(0)
                assert await pg.locator("[data-results-edit-href]").count() == 0
                await pg.reload()
                await expect(pg.locator(f'[data-today-complete="{paused.id}"]')).to_have_count(0)
                denied = await client.post(
                    f"/web/tasks/{paused.id}/complete", form={"expected_version": 1, "_csrf": csrf}, max_redirects=0
                )
                assert denied.status in {403, 404, 409}
            except Exception as error:
                actions = [evt for evt in server_responses if evt[0] == "POST" or evt[1] == "/web/"]
                error.add_note(f"Observed ASGI actions / dashboard navigations (no request data): {actions[-18:]}")
                raise
            finally:
                await browser.close()


async def test_signed_task_list_today_private_setup_parity(workspace, monkeypatch):
    """Same visible tasks and ordinary edit rights, two independent private drafts."""
    from types import SimpleNamespace

    from httpx import ASGITransport, AsyncClient
    from playwright.async_api import async_playwright, expect
    from sqlalchemy import func

    from app.core.access_catalog import workspace_grants
    from app.core.permissions import permission_scope
    from app.core.tenant_context import tenant_scope
    from app.models import AgentMessage, Job, WorkspaceRole
    from app.models.planner import TaskRun
    from app.services.task_editor_drafts import save_draft
    from tests.web.test_p22_t132_feed_db import _record

    require_isolated_schema()
    tenant = workspace.tenants[0]
    owner, editor = workspace.user, workspace.other_user
    password = "only-this-disposable-draft-parity-login"
    owner_note = "Private synthetic owner setup input"
    editor_note = "Private synthetic editor setup input"
    async with async_session_maker() as db, db.begin():
        manager = await db.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "manager"))
        assert manager is not None
        await db.execute(
            update(TenantUser)
            .where(TenantUser.user_id == editor.id, TenantUser.tenant_id == tenant.id)
            .values(role_id=manager, ai_chat_enabled=True)
        )
        await db.execute(
            update(User).where(User.id.in_([owner.id, editor.id])).values(hashed_password=get_password_hash(password))
        )
    same_day = _same_workspace_day(datetime.now(timezone.utc), tenant)
    with workspace.scope():
        private_setup = await task_service.create(
            CreateTask(
                title="Fixture shared task, private setup",
                due_at=same_day,
                visibility="workspace",
                assignee_id=editor.id,
            )
        )
        configured = await task_service.create(
            CreateTask(
                title="Fixture already configured task",
                due_at=same_day,
                visibility="workspace",
                assignee_id=editor.id,
            )
        )
        for task in (private_setup, configured):
            await save_draft(task.id, task.version, {"task_type": "social", "queries": owner_note})
    # The second task had an editor draft too, but a saved revision and a result now win.
    await _record(
        SimpleNamespace(tenant_id=tenant.id, id=configured.id),
        owner,
        completions=[("done", "done", datetime.now(timezone.utc) - timedelta(minutes=3))],
    )
    # Assemble an app with signed localhost-compatible cookies for the real Chromium click.
    with monkeypatch.context() as m:
        m.setattr(settings, "ENVIRONMENT", "development")
        app = create_application()

    card_path = f"/web/tasks/{private_setup.id}?tab=agent"
    conversation = f"task:{private_setup.id}"
    chat_path = f"/web/chat?conversation={conversation}&embedded=1"

    async def counts():
        async with async_session_maker() as db:
            return tuple(
                [
                    await db.scalar(select(func.count()).select_from(model).where(model.tenant_id == tenant.id))
                    for model in (AgentMessage, TaskRun, Job)
                ]
            )

    async def verify(actor, *, draft, can_chat, open_setup=False):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://today-draft-fixture.invalid"
        ) as client:
            sign_in = await client.get("/web/login")
            assert sign_in.status_code == 200
            token = BeautifulSoup(sign_in.text, "html.parser").select_one('input[name="_csrf"]')["value"]
            session = await client.post(
                "/web/login", data={"username": actor.username, "password": password, "_csrf": token}
            )
            assert session.status_code in {302, 303}
            select_space = await client.post("/web/workspaces/select", data={"tenant_id": tenant.id, "_csrf": token})
            assert select_space.status_code in {302, 303}

            for url, selector in (
                ("/web/tasks?scope=team", 'li[data-task-row="{task}"]'),
                ("/web/?scope=team", f'li[data-today-item="plan:task:{tenant.id}:{{task}}"]'),
            ):
                view = await client.get(url)
                assert view.status_code == 200
                assert owner_note not in view.text and editor_note not in view.text
                dom = BeautifulSoup(view.text, "html.parser")
                row = dom.select_one(selector.format(task=private_setup.id))
                saved = dom.select_one(selector.format(task=configured.id))
                assert row is not None and saved is not None
                result = f"/web/tasks/{private_setup.id}/results"
                assert bool(row.select(f'a[href="{result}"]')) is not draft
                if "/web/tasks" in url:
                    resume_ctas = [
                        link
                        for link in row.select(f'a[href="/web/tasks/{private_setup.id}?tab=agent"]')
                        if link.get_text(strip=True) == "Завершить настройку с агентом"
                    ]
                else:
                    resume_ctas = row.select(
                        f'a[href="/web/chat?conversation=task:{private_setup.id}"][data-task-chat-open]'
                    )
                assert len(resume_ctas) == int(can_chat)
                assert saved.select_one(f'a[data-task-results-open="/web/tasks/{configured.id}/results"]')
                assert "Завершить настройку с агентом" not in saved.get_text()
            if open_setup:
                resumed = await client.get(card_path)
                assert resumed.status_code == 200
                # An existing task renders Manage by default. The real editor JS
                # selects ?tab=agent and sets iframe.src from the pinned URL.
                frame = BeautifulSoup(resumed.text, "html.parser").select_one("[data-hub-agent-frame][data-src]")
                assert frame and frame["data-src"] == chat_path

    async def verify_browser_resume():
        exchanges = []
        async with local_http(observe_http(app, exchanges)) as base, async_playwright() as p:
            browser = await p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
            try:
                context = await browser.new_context(
                    base_url=base, viewport={"width": 1440, "height": 900}, service_workers="block"
                )
                await context.route(re.compile(r"^(?!" + re.escape(base) + r"(?:/|$))"), lambda route: route.abort())
                token = await login(context, owner, password)
                selected = await context.request.post(
                    "/web/workspaces/select", form={"tenant_id": tenant.id, "_csrf": token}, max_redirects=0
                )
                assert selected.status in {302, 303}
                page = await context.new_page()
                await page.goto("/web/?scope=team")
                row = page.locator(f'li[data-today-item="plan:task:{tenant.id}:{private_setup.id}"]')
                resume = row.locator(f'a[data-task-chat-open][href="/web/chat?conversation={conversation}"]')
                offset = len(exchanges)

                def embedded_task_chat(response):
                    url = urlsplit(response.url)
                    return (
                        response.request.method == "GET"
                        and url.path == "/web/chat"
                        and parse_qs(url.query) == {"conversation": [conversation], "embedded": ["1"]}
                    )

                async with page.expect_response(embedded_task_chat) as chat_loaded:
                    await resume.click()
                assert (await chat_loaded.value).status == 200
                drawer = page.locator("#task-chat-drawer")
                await expect(drawer).to_be_visible()
                frame = drawer.locator("iframe[data-task-chat-frame]")
                await expect(frame).to_be_visible()
                src = await frame.get_attribute("src")
                assert src and src.startswith(base)
                parsed_src = urlsplit(src)
                assert parsed_src.path == "/web/chat"
                assert parse_qs(parsed_src.query) == {"conversation": [conversation], "embedded": ["1"]}
                await expect(frame.content_frame.locator(".chat-composer")).to_have_count(1)
                assert not [entry for entry in exchanges[offset:] if entry[0] == "POST"]
            finally:
                await browser.close()

    before = await counts()
    await verify(owner, draft=True, can_chat=True, open_setup=True)
    await verify_browser_resume()
    # The second actor has ordinary UPDATE and enabled chat. The card and task
    # are readable but the owner's draft is not a reason to suppress Results.
    await verify(editor, draft=False, can_chat=False)
    assert await counts() == before

    with tenant_scope(tenant.id), permission_scope(editor, member_grants=workspace_grants("manager")):
        await save_draft(private_setup.id, private_setup.version, {"task_type": "social", "queries": editor_note})
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(TenantUser)
            .where(TenantUser.tenant_id == tenant.id, TenantUser.user_id == editor.id)
            .values(ai_chat_enabled=False)
        )
    before = await counts()
    await verify(editor, draft=True, can_chat=False)
    assert await counts() == before


async def test_today_plan_uses_executed_schedules_latest_scheduled_outcome_and_same_day_closure(workspace):
    from app.core.pii import encrypt_pii
    from app.services.workspace.today import TodayProjection, TodayRepository
    from tests.tasks.test_p22_t71_web_contracts import web_plan
    from tests.unit_web.test_p20_t07_today_home import ALL_RIGHTS, FakePerms
    from tests.web.test_p22_t132_feed_db import _record

    require_isolated_schema()
    tenant = workspace.tenants[0]
    user = workspace.user
    now = datetime.now(timezone.utc)
    tomorrow = now + timedelta(days=1)

    async def make_task(name):
        with workspace.scope(0):
            item = await task_service.create(CreateTask(title=name, visibility="workspace"))
        return type("TaskRef", (), {"id": item.id, "title": item.title, "tenant_id": tenant.id})()

    async def scheduled(task, status, completions):
        run_id = await _record(task, user, completions=completions, scheduled=True, status=status)
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(TaskTrigger)
                .where(TaskTrigger.tenant_id == tenant.id, TaskTrigger.task_id == task.id)
                .values(enabled=True, next_due_at=tomorrow)
            )
        return run_id

    async def later_scheduled(task, source_run_id, status):
        async with async_session_maker() as db, db.begin():
            source = await db.get(TaskRun, source_run_id)
            snapshot = encrypt_pii(json.dumps({"plan": web_plan(), "resources": []}))
            run = TaskRun(
                tenant_id=tenant.id,
                task_id=task.id,
                revision=source.revision,
                trigger_id=source.trigger_id,
                occurrence_at=now + timedelta(minutes=1, seconds=uuid4().int % 50),
                manual_actor_id=None,
                request_key=None,
                fingerprint=uuid4().hex,
                principal_id=user.id,
                status=status,
                effective_at=now,
                admitted_inputs_encrypted=snapshot,
                result=source.result if status in {"done", "failed"} else None,
            )
            db.add(run)
            await db.flush()
            return run.id

    only_pending = await make_task("Only pending scheduled admission")
    only_skipped = await make_task("Only skipped scheduled admission")
    scheduled_done = await make_task("Scheduled success then manual failure")
    scheduled_failed = await make_task("Scheduled failure then manual success")
    scheduled_done_then_pending = await make_task("Scheduled success then later pending admission")
    scheduled_done_then_skipped = await make_task("Scheduled success then later skipped admission")
    scheduled_done_then_cancelled = await make_task("Scheduled success then later cancelled admission")
    scheduled_success_then_failure = await make_task("Scheduled success then successive failure")
    scheduled_failure_then_success = await make_task("Scheduled failure then successive success")
    closed_scheduled = await make_task("Closed today scheduled task")
    closed_plain = await make_task("Closed today ordinary task")
    final_scheduled = await make_task("Final exhausted scheduled occurrence")

    await scheduled(only_pending, "pending", [])
    await scheduled(only_skipped, "skipped", [])
    done_run = await scheduled(scheduled_done, "done", [("done", "done", now)])
    await scheduled(scheduled_failed, "failed", [("failed", "failed", now)])
    done_run_pending = await scheduled(scheduled_done_then_pending, "done", [("done", "done", now)])
    await later_scheduled(scheduled_done_then_pending, done_run_pending, "pending")
    done_run_skipped = await scheduled(scheduled_done_then_skipped, "done", [("done", "done", now)])
    await later_scheduled(scheduled_done_then_skipped, done_run_skipped, "skipped")
    done_run_cancelled = await scheduled(scheduled_done_then_cancelled, "done", [("done", "done", now)])
    await later_scheduled(scheduled_done_then_cancelled, done_run_cancelled, "cancelled")
    success_run = await scheduled(scheduled_success_then_failure, "done", [("done", "done", now)])
    await later_scheduled(scheduled_success_then_failure, success_run, "failed")
    failure_run = await scheduled(scheduled_failure_then_success, "failed", [("failed", "failed", now)])
    await later_scheduled(scheduled_failure_then_success, failure_run, "done")
    await _record(scheduled_done, user, completions=[("failed", "failed", now)], status="failed")
    await _record(scheduled_failed, user, completions=[("done", "done", now)], status="done")
    await scheduled(final_scheduled, "done", [("done", "done", now)])
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(Task)
            .where(Task.id == final_scheduled.id, Task.tenant_id == tenant.id)
            .values(recurrence="FREQ=DAILY;COUNT=1", due_at=now - timedelta(hours=1), timezone="UTC")
        )
        await db.execute(
            update(TaskTrigger)
            .where(TaskTrigger.task_id == final_scheduled.id, TaskTrigger.tenant_id == tenant.id)
            .values(enabled=False, next_due_at=None)
        )
    await _record(closed_scheduled, user, completions=[("done", "done", now)], scheduled=True, status="done")
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(TaskTrigger)
            .where(TaskTrigger.tenant_id == tenant.id, TaskTrigger.task_id == closed_scheduled.id)
            .values(enabled=True, next_due_at=tomorrow)
        )
        await db.execute(
            update(Task)
            .where(Task.tenant_id == tenant.id, Task.id.in_([closed_scheduled.id, closed_plain.id]))
            .values(status="done", completed_at=now)
        )

    class Repo(TodayRepository):
        async def today_calendar_events(self, *args, **kwargs):
            return []

        async def followups(self, *args, **kwargs):
            return []

    perms = FakePerms(ALL_RIGHTS, is_owner=True, workspace_role="OWNER")
    with workspace.scope(0):
        section = await TodayProjection(
            workspace_id=tenant.id,
            user_id=user.id,
            perms=perms,
            repository=Repo(),
            now=now,
            tz="UTC",
        ).build_today_plan_section()

    agenda = section.meta["agenda"]
    today_ids = {row["id"] for row in agenda["today"]}
    all_ids = {row["id"] for bucket in agenda.values() for row in bucket}
    assert only_pending.id not in today_ids and only_skipped.id not in today_ids
    assert only_pending.id not in all_ids or only_pending.id in {row["id"] for row in agenda["current"]}
    by_today_id = {row["id"]: row for row in agenda["today"]}
    assert scheduled_done.id in today_ids and by_today_id[scheduled_done.id]["schedule_run_done"] is False
    assert by_today_id[scheduled_done.id]["last_run_label"] == "Ошибка"
    assert scheduled_failed.id in today_ids and by_today_id[scheduled_failed.id]["schedule_run_done"] is False
    assert by_today_id[scheduled_failed.id]["last_run_label"] == "Успех"
    assert final_scheduled.id in today_ids and by_today_id[final_scheduled.id]["schedule_run_done"] is True
    assert scheduled_done_then_pending.id not in today_ids
    assert scheduled_done_then_skipped.id not in today_ids
    assert scheduled_done_then_cancelled.id not in today_ids
    assert (
        scheduled_success_then_failure.id in today_ids
        and by_today_id[scheduled_success_then_failure.id]["schedule_run_done"] is False
    )
    assert (
        scheduled_failure_then_success.id in today_ids
        and by_today_id[scheduled_failure_then_success.id]["schedule_run_done"] is True
    )

    completed = {row["id"]: row for row in agenda["completed"]}
    assert closed_scheduled.id in completed and completed[closed_scheduled.id]["is_done"] is True
    assert completed[closed_scheduled.id]["can_reopen"] is False
    assert closed_plain.id in completed and completed[closed_plain.id]["can_reopen"] is True
    assert only_pending.id not in completed and only_skipped.id not in completed


async def test_results_get_is_read_only_and_seen_write_enforces_csrf_task_run_access_and_storage(
    workspace, monkeypatch
):
    import httpx
    from sqlalchemy.exc import SQLAlchemyError

    from app.services.workspace import today_feed
    from tests.web.test_p22_t132_feed_db import _record, _task

    require_isolated_schema()
    user = workspace.user
    tenant = workspace.tenants[0]
    other_tenant = workspace.tenants[1]
    password = "only-this-disposable-ack-login"
    async with async_session_maker() as db, db.begin():
        await db.execute(update(User).where(User.id == user.id).values(hashed_password=get_password_hash(password)))
    task_a = await _task(workspace, 0, "Ack fixture A")
    task_b = await _task(workspace, 0, "Ack fixture B")
    task_other_ws = await _task(workspace, 1, "Ack fixture other workspace")
    done = [("done", "done", datetime.now(timezone.utc) - timedelta(minutes=2))]
    run_a = await _record(task_a, user, completions=done)
    run_b = await _record(task_b, user, completions=done)
    await _record(task_other_ws, user, completions=done)

    with monkeypatch.context() as m:
        m.setattr(settings, "ENVIRONMENT", "development")
        app = create_application()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        login_page = await client.get("/web/login")
        csrf = BeautifulSoup(login_page.text, "html.parser").select_one('input[name="_csrf"]')["value"]
        logged = await client.post(
            "/web/login",
            data={"username": user.username, "password": password, "_csrf": csrf},
            follow_redirects=False,
        )
        assert logged.status_code == 302 and logged.headers["cache-control"] == "private, no-store"
        home = await client.get("/web/")
        assert home.status_code == 200 and home.headers["cache-control"] == "private, no-store"
        for page_path in (
            "/web/tasks",
            "/web/settings?tab=account",
            "/web/notifications/inbox",
            "/web/tasks/discovery/sandbox",
        ):
            routed = await client.get(page_path)
            assert routed.status_code == 200, page_path
            assert routed.headers["cache-control"] == "private, no-store", page_path
        csrf = BeautifulSoup(home.text, "html.parser").select_one('input[name="_csrf"]')["value"]

        async def read_count(run_id):
            async with async_session_maker() as db:
                return await db.scalar(
                    select(today_result_reads.c.run_id).where(
                        today_result_reads.c.tenant_id == tenant.id,
                        today_result_reads.c.user_id == user.id,
                        today_result_reads.c.run_id == run_id,
                    )
                )

        partial = await client.get(
            f"/web/tasks/{task_a.id}/results",
            params={"partial": 1, "run_id": run_a},
            headers={"accept": "text/html"},
        )
        assert partial.status_code == 200
        view = BeautifulSoup(partial.text, "html.parser").select_one("[data-task-results-view]")
        assert view["data-results-selected-run"] == str(run_a)
        assert view["data-results-ack-url"] == f"/web/today/results/{tenant.id}/{run_a}/seen"
        assert view["data-results-ack-task"] == str(task_a.id)
        assert view["data-results-ack-csrf"]
        assert await read_count(run_a) is None  # GET never writes seen state

        mismatched = await client.get(f"/web/tasks/{task_a.id}/results", params={"partial": 1, "run_id": run_b})
        assert mismatched.status_code == 404
        missing = await client.get(f"/web/tasks/{task_a.id}/results", params={"partial": 1, "run_id": 2_000_000_000})
        assert missing.status_code == 404
        wrong_posts_run = await client.get(
            f"/web/tasks/{task_a.id}/results/posts",
            params={"list": "unanalyzed", "run_id": run_b, "offset": 0, "limit": 10},
        )
        assert wrong_posts_run.status_code == 404
        invalid_posts_run = await client.get(
            f"/web/tasks/{task_a.id}/results/posts",
            params={"list": "unanalyzed", "run_id": "not-a-run", "offset": 0, "limit": 10},
        )
        assert invalid_posts_run.status_code == 404
        assert await read_count(run_a) is None

        seen_url = f"/web/today/results/{tenant.id}/{run_a}/seen"
        ajax = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}
        invalid_csrf = await client.post(seen_url, data={"_csrf": "invalid", "task_id": str(task_a.id)}, headers=ajax)
        assert invalid_csrf.status_code == 403 and await read_count(run_a) is None
        missing_task = await client.post(seen_url, data={"_csrf": csrf}, headers=ajax)
        assert missing_task.status_code == 404 and await read_count(run_a) is None
        mismatched_task = await client.post(seen_url, data={"_csrf": csrf, "task_id": str(task_b.id)}, headers=ajax)
        assert mismatched_task.status_code == 404 and await read_count(run_a) is None
        wrong_workspace = await client.post(
            f"/web/today/results/{other_tenant.id}/{run_a}/seen",
            data={"_csrf": csrf, "task_id": str(task_a.id)},
            headers=ajax,
        )
        assert wrong_workspace.status_code == 404 and await read_count(run_a) is None

        def unavailable():
            raise SQLAlchemyError("synthetic storage failure")

        with monkeypatch.context() as m:
            m.setattr(today_feed, "async_session_maker", unavailable)
            failed_storage = await client.post(seen_url, data={"_csrf": csrf, "task_id": str(task_a.id)}, headers=ajax)
        assert failed_storage.status_code == 503
        assert failed_storage.json()["error"] == "storage_unavailable"
        assert await read_count(run_a) is None

        from sqlalchemy.ext.asyncio import AsyncSession

        real_scalars = AsyncSession.scalars
        failure_state = {"mode": "once", "remaining": 1}

        async def failing_projection_scalars(self, statement, *args, **kwargs):
            sql = str(statement)
            if "task_runs" in sql and "admitted_inputs_encrypted" in sql:
                if failure_state["mode"] == "always":
                    raise SQLAlchemyError("synthetic projection storage failure")
                if failure_state["mode"] == "once" and failure_state["remaining"] > 0:
                    failure_state["remaining"] -= 1
                    raise SQLAlchemyError("synthetic projection storage failure")
            return await real_scalars(self, statement, *args, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(AsyncSession, "scalars", failing_projection_scalars)
            partial_feed = await client.get("/web/")
            failure_state["mode"] = "always"
            projection_get = await client.get(f"/web/tasks/{task_a.id}/results", params={"partial": 1, "run_id": run_a})
            projection_write = await client.post(
                seen_url, data={"_csrf": csrf, "task_id": str(task_a.id)}, headers=ajax
            )
        assert partial_feed.status_code == 200
        partial_dom = BeautifulSoup(partial_feed.text, "html.parser")
        assert partial_dom.select_one(f'[data-fresh-run="{run_a}"]') is None
        assert "Часть результатов сейчас нельзя проверить." in partial_feed.text
        assert projection_get.status_code == 503
        assert projection_write.status_code == 503
        assert projection_write.json()["error"] == "storage_unavailable"
        assert await read_count(run_a) is None

        failure_state.update(mode="always", remaining=0)
        with monkeypatch.context() as m:
            m.setattr(AsyncSession, "scalars", failing_projection_scalars)
            unavailable_feed = await client.get("/web/")
        assert unavailable_feed.status_code == 200
        unavailable_dom = BeautifulSoup(unavailable_feed.text, "html.parser")
        assert unavailable_dom.select_one(f'[data-fresh-run="{run_a}"]') is None
        assert "Не удалось проверить непросмотренные результаты." in unavailable_feed.text

        saved = await client.post(seen_url, data={"_csrf": csrf, "task_id": str(task_a.id)}, headers=ajax)
        assert saved.status_code == 200 and saved.json()["ok"] is True
        assert await read_count(run_a) == run_a

        # Membership revocation conceals both the results view and the explicit seen write.
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == tenant.id, TenantUser.user_id == user.id)
                .values(is_active=False)
            )
        revoked_view = await client.get(f"/web/tasks/{task_b.id}/results", params={"partial": 1, "run_id": run_b})
        assert revoked_view.status_code == 404
        revoked_write = await client.post(
            f"/web/today/results/{tenant.id}/{run_b}/seen",
            data={"_csrf": csrf, "task_id": str(task_b.id)},
            headers=ajax,
        )
        assert revoked_write.status_code == 404
        assert await read_count(run_b) is None


async def test_signed_fresh_feed_caps_at_twelve_and_persisted_unread_thirteenth_remains(workspace, monkeypatch):
    import httpx

    from tests.web.test_p22_t132_feed_db import _record, _task

    require_isolated_schema()
    user = workspace.user
    tenant = workspace.tenants[0]
    now = datetime.now(timezone.utc)
    task = await _task(workspace, 0, "Fresh feed cap fixture")
    run_ids = []
    for index in range(13):
        run_ids.append(
            await _record(
                task,
                user,
                completions=[("done", "done", now - timedelta(minutes=index + 1))],
                refs=[{"kind": "web_analysis", "summary": f"Cap fixture result {index + 1:02d}"}],
            )
        )
    pw = "only-this-disposable-feed-cap-login"
    async with async_session_maker() as db, db.begin():
        await db.execute(update(User).where(User.id == user.id).values(hashed_password=get_password_hash(pw)))
    with monkeypatch.context() as m:
        m.setattr(settings, "ENVIRONMENT", "development")
        app = create_application()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        login_page = await client.get("/web/login")
        csrf = BeautifulSoup(login_page.text, "html.parser").select_one('input[name="_csrf"]')["value"]
        logged = await client.post(
            "/web/login", data={"username": user.username, "password": pw, "_csrf": csrf}, follow_redirects=False
        )
        assert logged.status_code == 302
        home = await client.get("/web/")
        assert home.status_code == 200
        dom = BeautifulSoup(home.text, "html.parser")
        csrf = dom.select_one('input[name="_csrf"]')["value"]
        rows = dom.select("[data-fresh-run]")
        assert len(rows) == 12
        visible_ids = {int(row["data-fresh-run"]) for row in rows}
        assert visible_ids == set(run_ids[:12])
        assert run_ids[12] not in visible_ids
        assert (
            dom.select_one(".today-fresh-results .today-results-title-wrap .today-count").get_text(strip=True) == "12"
        )
        ajax = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}
        for run_id in run_ids[:12]:
            response = await client.post(
                f"/web/today/results/{tenant.id}/{run_id}/seen",
                data={"_csrf": csrf, "task_id": str(task.id)},
                headers=ajax,
            )
            assert response.status_code == 200 and response.json()["ok"] is True
        async with async_session_maker() as db:
            saved = list(
                await db.scalars(
                    select(today_result_reads.c.run_id).where(
                        today_result_reads.c.tenant_id == tenant.id,
                        today_result_reads.c.user_id == user.id,
                    )
                )
            )
        assert set(saved) == set(run_ids[:12])
        assert run_ids[12] not in saved
        second = await client.get("/web/")
        assert second.status_code == 200
        second_dom = BeautifulSoup(second.text, "html.parser")
        second_rows = second_dom.select("[data-fresh-run]")
        assert [int(row["data-fresh-run"]) for row in second_rows] == [run_ids[12]]
        assert (
            second_dom.select_one(".today-fresh-results .today-results-title-wrap .today-count").get_text(strip=True)
            == "1"
        )


async def test_signed_browser_feed_bounded_after_twelve_visible_acks_and_refresh_shows_thirteenth(
    workspace, monkeypatch
):
    from playwright.async_api import async_playwright, expect

    from tests.web.test_p22_t132_feed_db import _record, _task

    require_isolated_schema()
    user = workspace.user
    tenant = workspace.tenants[0]
    now = datetime.now(timezone.utc)
    task = await _task(workspace, 0, "Browser feed cap fixture")
    run_ids = []
    for index in range(13):
        run_ids.append(
            await _record(
                task,
                user,
                completions=[("done", "done", now - timedelta(minutes=index + 1))],
                refs=[{"kind": "web_analysis", "summary": f"Browser cap result {index + 1:02d}"}],
            )
        )
    pw = "only-this-disposable-browser-cap-login"
    async with async_session_maker() as db, db.begin():
        await db.execute(update(User).where(User.id == user.id).values(hashed_password=get_password_hash(pw)))
    with monkeypatch.context() as m:
        m.setattr(settings, "ENVIRONMENT", "development")
        app = create_application()
    async with local_http(app) as base, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = await browser.new_context(
            base_url=base, viewport={"width": 1440, "height": 900}, service_workers="block"
        )
        await context.route(re.compile(r"^(?!" + re.escape(base) + r"(?:/|$))"), lambda route: route.abort())
        pg = await context.new_page()
        try:
            csrf = await login(context, user, pw)
            selected = await context.request.post(
                "/web/workspaces/select", form={"_csrf": csrf, "tenant_id": tenant.id}, max_redirects=0
            )
            assert selected.status in {302, 303}
            await pg.goto("/web/")
            rows = pg.locator("[data-fresh-run]")
            await expect(rows).to_have_count(12)
            visible = {int(await rows.nth(i).get_attribute("data-fresh-run")) for i in range(12)}
            assert visible == set(run_ids[:12])
            assert run_ids[12] not in visible
            await expect(pg.locator(".today-fresh-results .today-results-title-wrap .today-count")).to_have_text("12")
            modal = pg.locator("#task-results-modal")
            for index, run_id in enumerate(run_ids[:12]):
                row = pg.locator(f'[data-fresh-run="{run_id}"]')
                await expect(row).to_be_visible()
                await row.get_by_role("link").click()
                await expect(modal.locator("[data-task-results-view]")).to_contain_text(
                    f"Browser cap result {index + 1:02d}"
                )
                await expect(row).to_have_count(0)
                await pg.keyboard.press("Escape")
                await expect(modal).not_to_be_visible()
            done = pg.locator("[data-fresh-visible-done]")
            await expect(done).to_be_visible()
            await expect(done).to_contain_text("Видимые новые результаты просмотрены")
            await expect(done.locator("[data-fresh-refresh]")).to_have_attribute("href", "/web/")
            assert "новых непросмотренных результатов нет" not in await pg.content()
            assert await pg.locator("[data-fresh-run]").count() == 0
            assert await pg.locator(".today-fresh-results .today-results-title-wrap .today-count").count() == 0
            async with async_session_maker() as db:
                saved = list(
                    await db.scalars(
                        select(today_result_reads.c.run_id).where(
                            today_result_reads.c.tenant_id == tenant.id,
                            today_result_reads.c.user_id == user.id,
                        )
                    )
                )
            assert set(saved) == set(run_ids[:12])
            assert run_ids[12] not in saved
            async with pg.expect_response(
                lambda r: r.request.method == "GET" and urlsplit(r.url).path == "/web/"
            ) as refreshed:
                await done.locator("[data-fresh-refresh]").click()
            assert (await refreshed.value).status == 200
            await pg.wait_for_load_state("domcontentloaded")
            remaining = pg.locator("[data-fresh-run]")
            await expect(remaining).to_have_count(1)
            assert int(await remaining.first.get_attribute("data-fresh-run")) == run_ids[12]
            await expect(pg.locator(".today-fresh-results .today-results-title-wrap .today-count")).to_have_text("1")
            await expect(pg.locator("[data-fresh-visible-done]")).to_have_count(0)
        finally:
            await browser.close()


async def test_triage_only_run_stays_unread_because_results_view_does_not_render_it(workspace, monkeypatch):
    import httpx

    from app.core.pii import encrypt_pii
    from tests.jobs.test_p22_t03_execution_plan_db import _connection
    from tests.tasks.test_p22_t71_web_contracts import web_plan
    from tests.web.test_p22_t132_feed_db import _record, _task

    require_isolated_schema()
    user = workspace.user
    tenant = workspace.tenants[0]
    conn_id, pin = await _connection(workspace)
    control_task = await _task(workspace, 0, "Visible fresh-result control")
    control_run = await _record(
        control_task,
        user,
        completions=[("done", "done", datetime.now(timezone.utc) - timedelta(minutes=1))],
        refs=[{"kind": "web_analysis", "summary": "Visible positive control summary"}],
    )
    task = await _task(workspace, 0, "Triage-only fixture run")
    run_id = await _record(
        task,
        user,
        completions=[("done", "done", datetime.now(timezone.utc) - timedelta(minutes=2))],
        refs=[{"kind": "triage_thread", "thread_id": 123, "connection_id": conn_id, "category": "needs_reply"}],
    )
    snapshot = encrypt_pii(
        json.dumps(
            {
                "plan": web_plan(),
                "resources": [],
                "correspondence_accounts": {"triage": [{"id": conn_id, "pin": pin}]},
            }
        )
    )
    async with async_session_maker() as db, db.begin():
        await db.execute(update(TaskRun).where(TaskRun.id == run_id).values(admitted_inputs_encrypted=snapshot))
    pw = "only-this-disposable-triage-login"
    async with async_session_maker() as db, db.begin():
        await db.execute(update(User).where(User.id == user.id).values(hashed_password=get_password_hash(pw)))
    with monkeypatch.context() as m:
        m.setattr(settings, "ENVIRONMENT", "development")
        app = create_application()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        login_page = await client.get("/web/login")
        csrf = BeautifulSoup(login_page.text, "html.parser").select_one('input[name="_csrf"]')["value"]
        logged = await client.post(
            "/web/login", data={"username": user.username, "password": pw, "_csrf": csrf}, follow_redirects=False
        )
        assert logged.status_code == 302
        home = await client.get("/web/")
        assert home.status_code == 200
        home_dom = BeautifulSoup(home.text, "html.parser")
        csrf = home_dom.select_one('input[name="_csrf"]')["value"]
        positive = home_dom.select_one(f'[data-fresh-run="{control_run}"]')
        assert positive is not None and control_task.title in positive.get_text()
        assert home_dom.select_one(f'[data-fresh-run="{run_id}"]') is None
        view = await client.get(
            f"/web/tasks/{task.id}/results", params={"partial": 1, "run_id": run_id}, headers={"accept": "text/html"}
        )
        assert view.status_code == 404
        ajax = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}
        denied = await client.post(
            f"/web/today/results/{tenant.id}/{run_id}/seen",
            data={"_csrf": csrf, "task_id": str(task.id)},
            headers=ajax,
        )
        assert denied.status_code == 404
        async with async_session_maker() as db:
            assert (
                await db.scalar(
                    select(today_result_reads.c.run_id).where(
                        today_result_reads.c.tenant_id == tenant.id,
                        today_result_reads.c.user_id == user.id,
                        today_result_reads.c.run_id == run_id,
                    )
                )
                is None
            )


async def test_selected_collection_run_shows_its_own_first_page_and_collection_mode_digest_is_rejected(
    workspace, vk_sources
):
    from app.models import CollectedItem, DigestRun
    from app.services.workspace import task_results_view
    from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
    from tests.web.test_p22_t132_feed_db import _record, _task

    require_isolated_schema()
    user = workspace.user
    tenant = workspace.tenants[0]
    source = vk_sources[0]
    now = datetime.now(timezone.utc)
    plan = json.loads(_vk_collect(source))
    task = await _task(workspace, 0, "Collected paging fixture")
    async with async_session_maker() as db, db.begin():
        item_a = CollectedItem(
            tenant_id=tenant.id,
            source_id=source,
            content_hash="a" * 64,
            external_id="paged-a",
            content_type="post",
            text="Selected run A post",
            published_at=now - timedelta(hours=3),
        )
        db.add(item_a)
        await db.flush()
        item_a_id = item_a.id
        item_b_ids = []
        for index in range(10):
            item_b = CollectedItem(
                tenant_id=tenant.id,
                source_id=source,
                content_hash=f"{index:064d}",
                external_id=f"paged-b-{index}",
                content_type="post",
                text=f"Other run B post {index}",
                published_at=now - timedelta(minutes=10 + index),
            )
            db.add(item_b)
            await db.flush()
            item_b_ids.append(item_b.id)
    run_a = await _record(
        task,
        user,
        admitted=now - timedelta(hours=2),
        completions=[("done", "done", now - timedelta(minutes=2))],
        plan=plan,
        refs=[{"kind": "collected", "id": item_a_id, "source_ids": [source]}],
    )
    run_b = await _record(
        task,
        user,
        admitted=now - timedelta(hours=1),
        completions=[("done", "done", now - timedelta(minutes=1))],
        plan=plan,
        refs=[{"kind": "collected", "id": item_id, "source_ids": [source]} for item_id in item_b_ids],
    )
    with workspace.scope(0):
        payload = await task_results_view.task_results_payload(task.id, sort="desc", run_id=run_a)
        assert [post.get("title") for post in payload["collected_items"]] == ["Selected run A post"]
        assert task_results_view._displayed_run_ids(payload) == {run_a}
        assert run_b not in task_results_view._displayed_run_ids(payload)

    collect_task = await _task(workspace, 0, "Collection-mode digest fixture")
    async with async_session_maker() as db, db.begin():
        digest = DigestRun(
            tenant_id=tenant.id,
            period="day",
            period_start=now.date(),
            period_end=now.date(),
            channel="email",
            status="sent",
            content="Collection-mode digest body",
        )
        db.add(digest)
        await db.flush()
        digest_id = digest.id
    run_digest = await _record(
        collect_task,
        user,
        admitted=now - timedelta(hours=1),
        completions=[("done", "done", now - timedelta(minutes=1))],
        plan=plan,
        refs=[{"kind": "digest", "id": digest_id, "source_ids": [source]}],
    )
    with workspace.scope(0), pytest.raises(ValueError):
        await task_results_view.task_results_payload(collect_task.id, sort="desc", run_id=run_digest)


async def test_signed_selected_collection_paging_keeps_run_and_blocks_second_page(workspace, vk_sources, monkeypatch):
    from playwright.async_api import async_playwright, expect

    from app.models import CollectedItem
    from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
    from tests.web.test_p22_t132_feed_db import _record, _task

    require_isolated_schema()
    user = workspace.user
    tenant = workspace.tenants[0]
    source = vk_sources[0]
    now = datetime.now(timezone.utc)
    plan = json.loads(_vk_collect(source))
    task = await _task(workspace, 0, "Collection paging isolation fixture")
    expected_a_ids = []
    expected_b_ids = []
    async with async_session_maker() as db, db.begin():
        for index in range(1, 12):
            a_item = CollectedItem(
                tenant_id=tenant.id,
                source_id=source,
                content_hash=f"{index:064d}",
                external_id=f"paged-a-{index:02d}",
                content_type="post",
                text=f"Selected run A post {index:02d}",
                published_at=now - timedelta(hours=3, minutes=index),
            )
            b_item = CollectedItem(
                tenant_id=tenant.id,
                source_id=source,
                content_hash=f"{100 + index:064d}",
                external_id=f"paged-b-{index:02d}",
                content_type="post",
                text=f"Other run B post {index:02d}",
                published_at=now - timedelta(hours=1, minutes=index),
            )
            db.add_all([a_item, b_item])
            await db.flush()
            expected_a_ids.append(a_item.id)
            expected_b_ids.append(b_item.id)
    run_a = await _record(
        task,
        user,
        admitted=now - timedelta(hours=2),
        completions=[("done", "done", now - timedelta(minutes=2))],
        plan=plan,
        refs=[{"kind": "collected", "id": item_id, "source_ids": [source]} for item_id in expected_a_ids],
    )
    run_b = await _record(
        task,
        user,
        admitted=now - timedelta(hours=1),
        completions=[("done", "done", now - timedelta(minutes=1))],
        plan=plan,
        refs=[{"kind": "collected", "id": item_id, "source_ids": [source]} for item_id in expected_b_ids],
    )
    pw = "only-this-disposable-collection-paging-login"
    async with async_session_maker() as db, db.begin():
        await db.execute(update(User).where(User.id == user.id).values(hashed_password=get_password_hash(pw)))
    with monkeypatch.context() as m:
        m.setattr(settings, "ENVIRONMENT", "development")
        app = create_application()
    server_responses = []
    async with local_http(observe_http(app, server_responses)) as base:
        async with async_playwright() as p:
            browser = await p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
            context = await browser.new_context(
                base_url=base, viewport={"width": 1440, "height": 900}, service_workers="block"
            )
            await context.route(re.compile(r"^(?!" + re.escape(base) + r"(?:/|$))"), lambda route: route.abort())
            pg = await context.new_page()
            post_page_requests = []
            block_next = [True]

            async def route_posts(route):
                url = route.request.url
                post_page_requests.append(url)
                if block_next[0] and parse_qs(urlsplit(url).query).get("offset") == ["10"]:
                    await route.fulfill(status=503, content_type="text/html", body="blocked next page")
                else:
                    await route.continue_()

            await pg.route(re.compile(r".*/web/tasks/\d+/results/posts\?.*"), route_posts)
            try:
                csrf = await login(context, user, pw)
                selected = await context.request.post(
                    "/web/workspaces/select", form={"_csrf": csrf, "tenant_id": tenant.id}, max_redirects=0
                )
                assert selected.status in {302, 303}
                await pg.goto("/web/")
                row_a = pg.locator(f'[data-fresh-run="{run_a}"]')
                await expect(row_a).to_be_visible()
                await expect(pg.locator(f'[data-fresh-run="{run_b}"]')).to_be_visible()
                await row_a.get_by_role("link").click()
                modal = pg.locator("#task-results-modal")
                view = modal.locator("[data-task-results-view]")
                await expect(view).to_be_visible()
                await expect(view).to_have_attribute("data-results-selected-run", str(run_a))
                await expect(row_a).to_have_count(0)
                await expect(view.locator("[data-evidence-item]")).to_have_count(10)
                items = await view.locator("[data-evidence-item]").evaluate_all(
                    "(nodes) => nodes.map((node) => node.getAttribute('data-evidence-item'))"
                )
                assert items and all(str(item).startswith("paged-a-") for item in items)
                assert not await view.locator('[data-evidence-item^="paged-b-"]').count()
                assert "Other run B post" not in await view.inner_text()
                pager = view.locator("[data-posts-pager]")
                next_url = await pager.get_attribute("data-posts-next-url")
                assert next_url and f"run_id={run_a}" in next_url and "list=collected" in next_url
                await pager.locator("[data-posts-more]").click()
                await expect(pager.locator("[data-posts-status]")).to_contain_text("Не удалось загрузить публикации.")
                await expect(view.locator("[data-evidence-item]")).to_have_count(10)
                assert not await view.locator('[data-evidence-item^="paged-b-"]').count()
                assert post_page_requests
                assert all(parse_qs(urlsplit(url).query).get("run_id") == [str(run_a)] for url in post_page_requests)
                block_next[0] = False
                await pager.locator("[data-posts-more]").click()
                await expect(view.locator("[data-evidence-item]")).to_have_count(11)
                await expect(view.locator("[data-posts-pager]")).to_have_count(0)
                final_items = await view.locator("[data-evidence-item]").evaluate_all(
                    "(nodes) => nodes.map((node) => node.getAttribute('data-evidence-item'))"
                )
                assert len(final_items) == len(set(final_items)) == 11
                assert all(str(item).startswith("paged-a-") for item in final_items)
                assert not await view.locator('[data-evidence-item^="paged-b-"]').count()
                assert "Other run B post" not in await view.inner_text()
                assert len(post_page_requests) >= 2
                assert all(parse_qs(urlsplit(url).query).get("run_id") == [str(run_a)] for url in post_page_requests)
                assert [entry for entry in server_responses if entry[0] == "POST" and entry[1].endswith("/seen")] == [
                    ("POST", f"/web/today/results/{tenant.id}/{run_a}/seen", 200, "")
                ]
                async with async_session_maker() as db:
                    assert (
                        await db.scalar(
                            select(today_result_reads.c.run_id).where(
                                today_result_reads.c.tenant_id == tenant.id,
                                today_result_reads.c.user_id == user.id,
                                today_result_reads.c.run_id == run_a,
                            )
                        )
                        == run_a
                    )
                    assert (
                        await db.scalar(
                            select(today_result_reads.c.run_id).where(
                                today_result_reads.c.tenant_id == tenant.id,
                                today_result_reads.c.user_id == user.id,
                                today_result_reads.c.run_id == run_b,
                            )
                        )
                        is None
                    )
            finally:
                await browser.close()


async def test_signed_historical_analysis_after_collect_only_plan_visible_before_ack_modal_and_standalone(
    workspace, vk_sources, monkeypatch
):
    from types import SimpleNamespace

    from playwright.async_api import async_playwright, expect

    from app.models import AIAnalytics
    from app.models.planner import TaskPlanRevision
    from app.services.execution_plan_contracts import Binding, map_social_plan
    from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
    from tests.web.test_p22_t132_feed_db import _record

    require_isolated_schema()
    user = workspace.user
    tenant = workspace.tenants[0]
    source = vk_sources[0]
    now = datetime.now(timezone.utc)
    analysis_ids = []
    async with async_session_maker() as db, db.begin():
        scenario = AgentScenario(
            tenant_id=tenant.id,
            name=f"Historical analysis scenario {uuid4().hex[:8]}",
            base_prompt="Synthetic historical analysis",
            task_type="general",
        )
        db.add(scenario)
        await db.flush()
        scenario_id = scenario.id
        for index in (1, 2):
            row = AIAnalytics(
                tenant_id=tenant.id,
                source_id=source,
                analysis_date=now.date(),
                analysis_fingerprint=f"p22t141-history-{index}-{uuid4().hex}",
                summary_data={
                    "analysis_title": f"Исторический вывод {index}",
                    "analysis_summary": f"Исторический ответ {index} должен быть видим до отметки",
                    "main_topics": [],
                    "post_evidence": [],
                    "analysis_metadata": {"analysis_timestamp": "2026-12-24T09:00:00Z"},
                },
            )
            db.add(row)
            await db.flush()
            analysis_ids.append(row.id)
    with workspace.scope(0):
        created_task = await task_service.create(
            CreateTask(title="Historical analysis after collect-only plan", visibility="workspace")
        )
        analysis_plan = map_social_plan(
            {
                "task_plan": {
                    "source_scope": "selected",
                    "source_ids": [source],
                    "scenario_id": scenario_id,
                    "vk_access": {"mode": "api"},
                    "trigger": {"type": "schedule", "cron": "0 9 * * *"},
                }
            },
            job_type="analyze",
            bindings=(Binding(name="vk", capability="vk.posts.read", resource_id=source, vk_access={"mode": "api"}),),
        ).model_dump_json()
        analysis_revision = await execution_plan_service.publish(created_task.id, created_task.version, analysis_plan)
    task = SimpleNamespace(tenant_id=tenant.id, id=created_task.id, title=created_task.title)
    assert analysis_revision.revision == 1
    analysis_snapshot = json.loads(analysis_plan)
    run1 = await _record(
        task,
        user,
        admitted=now - timedelta(hours=2),
        completions=[("done", "done", now - timedelta(minutes=1))],
        plan=analysis_snapshot,
        refs=[{"kind": "analysis", "id": analysis_ids[0], "source_ids": [source]}],
    )
    run2 = await _record(
        task,
        user,
        admitted=now - timedelta(hours=1),
        completions=[("done", "done", now - timedelta(minutes=2))],
        plan=analysis_snapshot,
        refs=[{"kind": "analysis", "id": analysis_ids[1], "source_ids": [source]}],
    )
    with workspace.scope(0):
        collect_revision = await execution_plan_service.publish(
            created_task.id, analysis_revision.task_version, _vk_collect(source)
        )
    assert collect_revision.revision == 2
    async with async_session_maker() as db:
        revisions = list(
            await db.scalars(
                select(TaskPlanRevision.revision)
                .where(TaskPlanRevision.tenant_id == tenant.id, TaskPlanRevision.task_id == task.id)
                .order_by(TaskPlanRevision.revision)
            )
        )
        run_revisions = list(
            await db.scalars(select(TaskRun.revision).where(TaskRun.id.in_([run1, run2])).order_by(TaskRun.id))
        )
    assert revisions == [1, 2]
    assert run_revisions == [1, 1]
    summaries = {
        run1: "Исторический ответ 1 должен быть видим до отметки",
        run2: "Исторический ответ 2 должен быть видим до отметки",
    }
    pw = "only-this-disposable-history-analysis-login"
    async with async_session_maker() as db, db.begin():
        await db.execute(update(User).where(User.id == user.id).values(hashed_password=get_password_hash(pw)))
    with monkeypatch.context() as m:
        m.setattr(settings, "ENVIRONMENT", "development")
        app = create_application()
    async with local_http(app) as base, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = await browser.new_context(
            base_url=base, viewport={"width": 1440, "height": 900}, service_workers="block"
        )
        await context.route(re.compile(r"^(?!" + re.escape(base) + r"(?:/|$))"), lambda route: route.abort())
        pg = await context.new_page()
        try:
            csrf = await login(context, user, pw)
            selected = await context.request.post(
                "/web/workspaces/select", form={"_csrf": csrf, "tenant_id": tenant.id}, max_redirects=0
            )
            assert selected.status in {302, 303}
            ordinary = await context.request.get(f"/web/tasks/{task.id}/results")
            assert ordinary.status == 200
            ordinary_dom = BeautifulSoup(await ordinary.text(), "html.parser")
            ordinary_details = ordinary_dom.select_one('section[aria-label="Предыдущие выводы"] details')
            assert ordinary_details is not None and not ordinary_details.has_attr("open")
            await pg.goto("/web/")
            row1 = pg.locator(f'[data-fresh-run="{run1}"]')
            row2 = pg.locator(f'[data-fresh-run="{run2}"]')
            await expect(row1).to_be_visible()
            await expect(row2).to_be_visible()
            seen_checks = []

            async def guard_seen(route):
                run_id = int(urlsplit(route.request.url).path.split("/")[-2])
                expected_text = summaries.get(run_id)
                visible = await pg.get_by_text(expected_text, exact=False).first.is_visible()
                seen_checks.append((run_id, bool(visible)))
                await route.continue_()

            await pg.route("**/web/today/results/*/*/seen", guard_seen)
            await row1.get_by_role("link").click()
            modal_view = pg.locator("#task-results-modal [data-task-results-view]")
            await expect(modal_view).to_have_attribute("data-results-selected-run", str(run1))
            await expect(modal_view.get_by_text(summaries[run1], exact=False)).to_be_visible()
            await expect(row1).to_have_count(0)
            assert seen_checks == [(run1, True)]
            async with async_session_maker() as db:
                first_only = set(
                    await db.scalars(
                        select(today_result_reads.c.run_id).where(
                            today_result_reads.c.tenant_id == tenant.id,
                            today_result_reads.c.user_id == user.id,
                        )
                    )
                )
            assert first_only == {run1}
            await pg.keyboard.press("Escape")
            standalone = await pg.goto(base + f"/web/tasks/{task.id}/results?run_id={run2}")
            assert standalone is not None and standalone.status == 200
            standalone_view = pg.locator(f'[data-task-results-view][data-results-selected-run="{run2}"]')
            await expect(standalone_view).to_be_visible()
            await expect(standalone_view.get_by_text(summaries[run2], exact=False)).to_be_visible()
            await expect(standalone_view).to_have_attribute("data-results-ack-state", "done")
            assert seen_checks == [(run1, True), (run2, True)]
            async with async_session_maker() as db:
                saved = set(
                    await db.scalars(
                        select(today_result_reads.c.run_id).where(
                            today_result_reads.c.tenant_id == tenant.id,
                            today_result_reads.c.user_id == user.id,
                        )
                    )
                )
            assert saved == {run1, run2}
        finally:
            await browser.close()


async def test_filtered_results_suppress_deletion_controls_for_unfinished_sibling_and_read_only_viewer(
    workspace, vk_sources, monkeypatch
):
    import httpx

    from app.core.access_catalog import workspace_grants
    from app.core.permissions import permission_scope
    from app.core.tenant_context import tenant_scope
    from app.models import CollectedItem
    from app.services.workspace.task_results_view import task_results_payload
    from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
    from tests.web.test_p22_t132_feed_db import _record, _task

    require_isolated_schema()
    user = workspace.user
    tenant = workspace.tenants[0]
    now = datetime.now(timezone.utc)
    task = await _task(workspace, 0, "Deletion eligibility fixture")
    done_run = await _record(
        task,
        user,
        completions=[("done", "done", now - timedelta(minutes=2))],
        refs=[{"kind": "web_analysis", "summary": "Completed run result"}],
    )
    pending_run = await _record(
        task,
        user,
        status="pending",
        completions=[],
        refs=[{"kind": "web_analysis", "summary": "Unfinished sibling result"}],
    )
    with workspace.scope(0):
        filtered = await task_results_payload(task.id, run_id=done_run)
        assert filtered["run_count"] == 1
        assert filtered["can_delete_analysis"] is False
        assert filtered["can_delete_collected"] is False
        assert filtered["can_delete_results"] is False
        task_wide = await task_results_payload(task.id)
        assert task_wide["run_count"] == 2
        assert task_wide["can_delete_analysis"] is False
        assert task_wide["can_delete_results"] is False
    with tenant_scope(tenant.id), permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")):
        viewer = await task_results_payload(task.id, run_id=done_run)
        assert viewer["task"]["can_edit"] is False
        assert viewer["can_delete_analysis"] is False
        assert viewer["can_delete_collected"] is False
        assert viewer["can_delete_results"] is False
    assert pending_run != done_run

    source = vk_sources[0]
    collected_task = await _task(workspace, 0, "Collected deletion positive control")
    async with async_session_maker() as db, db.begin():
        item = CollectedItem(
            tenant_id=tenant.id,
            source_id=source,
            content_hash="d" * 64,
            external_id="delete-positive-1",
            content_type="post",
            text="Visible collected delete positive",
            published_at=now - timedelta(hours=1),
        )
        db.add(item)
        await db.flush()
        item_id = item.id
    collected_run = await _record(
        collected_task,
        user,
        admitted=now - timedelta(hours=2),
        completions=[("done", "done", now - timedelta(minutes=1))],
        plan=json.loads(_vk_collect(source)),
        refs=[{"kind": "collected", "id": item_id, "source_ids": [source]}],
    )
    with workspace.scope(0):
        ordinary = await task_results_payload(collected_task.id)
        assert ordinary["mode"] == "collection"
        assert ordinary["can_delete_collected"] is True
        assert ordinary["can_delete_results"] is True
        selected_collected = await task_results_payload(collected_task.id, run_id=collected_run)
        assert selected_collected["can_delete_collected"] is False
        assert selected_collected["can_delete_results"] is False
    pw = "only-this-disposable-delete-control-login"
    async with async_session_maker() as db, db.begin():
        await db.execute(update(User).where(User.id == user.id).values(hashed_password=get_password_hash(pw)))
    with monkeypatch.context() as m:
        m.setattr(settings, "ENVIRONMENT", "development")
        app = create_application()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        login_page = await client.get("/web/login")
        csrf = BeautifulSoup(login_page.text, "html.parser").select_one('input[name="_csrf"]')["value"]
        logged = await client.post(
            "/web/login", data={"username": user.username, "password": pw, "_csrf": csrf}, follow_redirects=False
        )
        assert logged.status_code == 302
        ordinary_page = await client.get(
            f"/web/tasks/{collected_task.id}/results", params={"partial": 1}, headers={"accept": "text/html"}
        )
        assert ordinary_page.status_code == 200
        assert "Visible collected delete positive" in ordinary_page.text
        assert "data-task-results-delete" in ordinary_page.text
        assert "data-task-results-item-delete" in ordinary_page.text
        selected_page = await client.get(
            f"/web/tasks/{collected_task.id}/results",
            params={"partial": 1, "run_id": collected_run},
            headers={"accept": "text/html"},
        )
        assert selected_page.status_code == 200
        assert "Visible collected delete positive" in selected_page.text
        assert "data-task-results-delete" not in selected_page.text
        assert "data-task-results-item-delete" not in selected_page.text


async def test_mode_mismatched_collection_digest_run_is_unoffered_get_rejected_and_unacknowledgeable(
    workspace, vk_sources, monkeypatch
):
    import httpx

    from app.models import DigestRun
    from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
    from tests.web.test_p22_t132_feed_db import _record, _task

    require_isolated_schema()
    user = workspace.user
    tenant = workspace.tenants[0]
    source = vk_sources[0]
    now = datetime.now(timezone.utc)
    control_task = await _task(workspace, 0, "Visible collection digest control")
    control_run = await _record(
        control_task,
        user,
        completions=[("done", "done", now - timedelta(minutes=1))],
        refs=[{"kind": "web_analysis", "summary": "Visible control for collection digest test"}],
    )
    collect_task = await _task(workspace, 0, "Collection-mode digest unoffered fixture")
    async with async_session_maker() as db, db.begin():
        digest = DigestRun(
            tenant_id=tenant.id,
            period="day",
            period_start=now.date(),
            period_end=now.date(),
            channel="email",
            status="sent",
            content="Collection-mode digest body must stay unread",
        )
        db.add(digest)
        await db.flush()
        digest_id = digest.id
    run_digest = await _record(
        collect_task,
        user,
        admitted=now - timedelta(hours=1),
        completions=[("done", "done", now - timedelta(minutes=2))],
        plan=json.loads(_vk_collect(source)),
        refs=[{"kind": "digest", "id": digest_id, "source_ids": [source]}],
    )
    pw = "only-this-disposable-digest-login"
    async with async_session_maker() as db, db.begin():
        await db.execute(update(User).where(User.id == user.id).values(hashed_password=get_password_hash(pw)))
    with monkeypatch.context() as m:
        m.setattr(settings, "ENVIRONMENT", "development")
        app = create_application()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        login_page = await client.get("/web/login")
        csrf = BeautifulSoup(login_page.text, "html.parser").select_one('input[name="_csrf"]')["value"]
        logged = await client.post(
            "/web/login", data={"username": user.username, "password": pw, "_csrf": csrf}, follow_redirects=False
        )
        assert logged.status_code == 302
        home = await client.get("/web/")
        assert home.status_code == 200
        home_dom = BeautifulSoup(home.text, "html.parser")
        csrf = home_dom.select_one('input[name="_csrf"]')["value"]
        positive = home_dom.select_one(f'[data-fresh-run="{control_run}"]')
        assert positive is not None and control_task.title in positive.get_text()
        assert home_dom.select_one(f'[data-fresh-run="{run_digest}"]') is None
        view = await client.get(
            f"/web/tasks/{collect_task.id}/results",
            params={"partial": 1, "run_id": run_digest},
            headers={"accept": "text/html"},
        )
        assert view.status_code == 404
        ajax = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}
        denied = await client.post(
            f"/web/today/results/{tenant.id}/{run_digest}/seen",
            data={"_csrf": csrf, "task_id": str(collect_task.id)},
            headers=ajax,
        )
        assert denied.status_code == 404
        async with async_session_maker() as db:
            assert (
                await db.scalar(
                    select(today_result_reads.c.run_id).where(
                        today_result_reads.c.tenant_id == tenant.id,
                        today_result_reads.c.user_id == user.id,
                        today_result_reads.c.run_id == run_digest,
                    )
                )
                is None
            )


async def test_new_task_conflicts_preserve_saved_state_and_literal_confirmation_prompts(workspace, monkeypatch):
    import httpx
    from sqlalchemy import func

    from app.models import AgentSession, KnowledgeSnippet, TaskChatBinding

    require_isolated_schema()
    user = workspace.user
    tenant = workspace.tenants[0]
    pw = "only-this-disposable-chat-conflict-login"
    captured = []

    async def fake_handle_web_message(text, **kwargs):
        captured.append(text)
        return "ok"

    monkeypatch.setattr("app.agent.runtime.handle_web_message", fake_handle_web_message)
    async with async_session_maker() as db, db.begin():
        await db.execute(update(User).where(User.id == user.id).values(hashed_password=get_password_hash(pw)))
        await db.execute(
            update(TenantUser)
            .where(TenantUser.tenant_id == tenant.id, TenantUser.user_id == user.id)
            .values(ai_chat_enabled=True)
        )
        snippet = KnowledgeSnippet(
            tenant_id=tenant.id,
            title="Saved cloud evidence",
            source_ref="knowledge:conflict-fixture",
            citation_anchor="#saved",
            data_boundary="cloud",
            context_type="knowledge",
            revision_hash="sha256:conflict",
            excerpt="Saved evidence body must reach the agent",
        )
        db.add(snippet)
        await db.flush()
        snippet_id = snippet.id
    with workspace.scope(0):
        task = await task_service.create(CreateTask(title="Chat conflict fixture task", visibility="workspace"))
    with monkeypatch.context() as m:
        m.setattr(settings, "ENVIRONMENT", "development")
        app = create_application()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        login_page = await client.get("/web/login")
        csrf = BeautifulSoup(login_page.text, "html.parser").select_one('input[name="_csrf"]')["value"]
        logged = await client.post(
            "/web/login", data={"username": user.username, "password": pw, "_csrf": csrf}, follow_redirects=False
        )
        assert logged.status_code == 302
        home = await client.get("/web/")
        csrf = BeautifulSoup(home.text, "html.parser").select_one('input[name="_csrf"]')["value"]
        ajax = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}
        seeded = await client.get(
            "/web/chat",
            params={"context_type": "knowledge", "context_id": snippet_id, "boundary": "cloud"},
            headers=ajax,
        )
        assert seeded.status_code == 200
        conflict_post = await client.post(
            "/web/chat",
            data={
                "_csrf": csrf,
                "text": "New task with stale evidence",
                "page_context": "new_task",
                "conversation": "main",
            },
            headers=ajax,
        )
        assert conflict_post.status_code == 409
        assert "Открыть весь чат" in conflict_post.json()["detail"]
        assert captured == []
        preserved = await client.post(
            "/web/chat",
            data={
                "_csrf": csrf,
                "text": "Check saved evidence",
                "conversation": "main",
            },
            headers=ajax,
        )
        assert preserved.status_code == 200
        assert captured and "Saved evidence body must reach the agent" in captured[-1]

        cleared = await client.get("/web/chat", params={"page_context": "new_task"})
        assert cleared.status_code == 200
        assert BeautifulSoup(cleared.text, "html.parser").select_one("[data-chat-page-context]")["value"] == "new_task"
        recovered = await client.post(
            "/web/chat",
            data={"_csrf": csrf, "text": "Create without evidence", "page_context": "new_task", "conversation": "main"},
            headers=ajax,
        )
        assert recovered.status_code == 200
        assert "Новая задача" in captured[-1] and "Saved evidence body" not in captured[-1]

        # A successful login must also remove evidence from a previous identity/session.
        await client.get(
            "/web/chat",
            params={"context_type": "knowledge", "context_id": snippet_id, "boundary": "cloud"},
            headers=ajax,
        )
        relogged = await client.post("/web/login", data={"username": user.username, "password": pw, "_csrf": csrf})
        assert relogged.status_code == 302
        clean_login = await client.post(
            "/web/chat",
            data={"_csrf": csrf, "text": "New task after login", "page_context": "new_task", "conversation": "main"},
            headers=ajax,
        )
        assert clean_login.status_code == 200
        assert "Saved evidence body" not in captured[-1]
        async with async_session_maker() as db, db.begin():
            main_session = AgentSession(
                tenant_id=tenant.id,
                channel="web",
                chat_id=str(user.id),
                kind="private",
                is_owner=False,
                is_active=True,
                state={"pending_confirmation": {"name": "task_delete", "args": {}}},
            )
            db.add(main_session)
            await db.flush()
            main_session_id = main_session.id
        for state in (
            {"pending_confirmation": {"name": "task_delete", "args": {}}},
            {"pending_attachment_confirmation": {"expires_at": "2099-01-01T00:00:00+00:00"}},
        ):
            async with async_session_maker() as db, db.begin():
                await db.execute(update(AgentSession).where(AgentSession.id == main_session_id).values(state=state))
            for reply in ("да", "нет"):
                response = await client.post(
                    "/web/chat",
                    data={
                        "_csrf": csrf,
                        "text": reply,
                        "page_context": "new_task",
                        "context_type": "",
                        "context_id": "",
                        "boundary": "cloud",
                        "conversation": "main",
                    },
                    headers=ajax,
                )
                assert response.status_code == 200
                assert captured[-1] == reply

        async def binding_counts():
            async with async_session_maker() as db:
                return (
                    await db.scalar(
                        select(func.count()).select_from(AgentSession).where(AgentSession.tenant_id == tenant.id)
                    ),
                    await db.scalar(
                        select(func.count()).select_from(TaskChatBinding).where(TaskChatBinding.tenant_id == tenant.id)
                    ),
                )

        before = await binding_counts()
        task_conflict = await client.post(
            "/web/chat",
            data={
                "_csrf": csrf,
                "text": "Create task from here",
                "page_context": "new_task",
                "context_type": "",
                "context_id": "",
                "boundary": "cloud",
                "conversation": f"task:{task.id}",
            },
            headers=ajax,
        )
        assert task_conflict.status_code == 409
        assert await binding_counts() == before
