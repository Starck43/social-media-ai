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

import pytest
import uvicorn
from bs4 import BeautifulSoup
from sqlalchemy import select, update

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.hashing import get_password_hash
from app.main import create_application
from app.models import AgentScenario, Tenant, TenantUser, User
from app.models.planner import Task, TaskTrigger, today_task_dispositions
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from tests.jobs.test_p22_t03_execution_plan_db import workspace  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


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
    await context.clear_cookies()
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
                due_at=now + timedelta(hours=2),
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
                due_at=now + timedelta(hours=2),
                visibility="workspace",
            )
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
                await expect(pg.locator(f'[data-task-results-view][data-results-task-id="{other.id}"]')).to_be_visible()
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
                await expect(pg.locator(f'[data-today-item="plan:task:{t1.id}:{paused.id}"]')).to_have_count(0)
                # Reload and new login (new cookie) must preserve this user's snooze/unread independently.
                await pg.reload()
                await expect(pg.locator(f'[data-fresh-run="{r1}"]')).to_be_visible()
                old_row = pg.locator(f'[data-fresh-run="{r1}"]')
                new_row = pg.locator(f'[data-fresh-run="{same_task_newer}"]')
                await expect(new_row).to_be_visible()
                await expect(old_row.get_by_role("link", name=ontime.title)).to_have_attribute(
                    "href", f"/web/tasks/{ontime.id}/results"
                )
                await old_row.get_by_role("link", name=ontime.title).click()
                await expect(pg.locator("#task-results-modal [data-task-results-view]")).to_be_visible()
                await pg.keyboard.press("Escape")
                await expect(old_row).to_be_visible()
                await expect(new_row).to_be_visible()
                assert not [(m, path) for m, path, _ in reqs if m == "POST" and path.endswith("/seen")]
                seen_resp = await client.post(
                    f"/web/today/results/{t1.id}/{r1}/seen",
                    form={"_csrf": csrf, "scope": "team", "show_dismissed": "1"},
                    max_redirects=0,
                )
                assert seen_resp.status == 303
                location = urlsplit(seen_resp.headers["location"])
                assert location.path == "/web/" and parse_qs(location.query) == {
                    "scope": ["team"],
                    "show_dismissed": ["1"],
                }
                assert (await pg.goto(seen_resp.headers["location"])).status == 200
                await expect(pg.locator(f'[data-fresh-run="{r1}"]')).to_have_count(0)
                await expect(new_row).to_be_visible()
                async with async_session_maker() as db:
                    assert (
                        await db.scalar(select(Task.status).where(Task.tenant_id == t1.id, Task.id == ontime.id))
                        == "todo"
                    )
                csrf = await login(context, user, pw)
                selected_again = await client.post(
                    "/web/workspaces/select", form={"_csrf": csrf, "tenant_id": t1.id}, max_redirects=0
                )
                assert selected_again.status in {302, 303}
                await pg.reload()
                await expect(pg.locator(f'[data-fresh-run="{r1}"]')).to_have_count(0)
                await expect(pg.locator(f'[data-today-item="plan:task:{t1.id}:{paused.id}"]')).to_have_count(0)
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
                csrf = await login(context, workspace.other_user, pw)
                await pg.reload()
                await expect(pg.locator(f'[data-today-complete="{paused.id}"]')).to_have_count(0)
                denied = await client.post(
                    f"/web/tasks/{paused.id}/complete", form={"expected_version": 1, "_csrf": csrf}, max_redirects=0
                )
                assert denied.status in {403, 404}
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
    with workspace.scope():
        private_setup = await task_service.create(
            CreateTask(
                title="Fixture shared task, private setup",
                due_at=datetime.now(timezone.utc) + timedelta(hours=2),
                visibility="workspace",
                assignee_id=editor.id,
            )
        )
        configured = await task_service.create(
            CreateTask(
                title="Fixture already configured task",
                due_at=datetime.now(timezone.utc) + timedelta(hours=2),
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
