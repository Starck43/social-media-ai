"""Saved analytics to canonical Tasks and Chat, with real membership and offline Chromium."""

import os
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from playwright.async_api import async_playwright
from sqlalchemy import select, update

from app.core.database import async_session_maker
from app.main import create_application
from app.models import AIAnalytics, Platform, Source, Task, TenantUser
from app.services.knowledge.workspace import resolve_context
from app.services.planner.tasks import PlannerUnavailable
from app.services.workspace.task_surface import quick_origin
from app.types import PlatformType, SourceType
from app.web.chat_workspace import build_context_cards
from tests.shared.web_session import session_cookie

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]
TITLE = 'Спрос на "кофе" & чай'
SUMMARY = "Рост спроса на кофе."


@pytest.fixture
async def analysis(workspace):
    async with async_session_maker() as db, db.begin():
        vk = await db.scalar(select(Platform.id).where(Platform.platform_type == PlatformType.VK))
        source = Source(
            tenant_id=workspace.tenants[0].id,
            platform_id=vk,
            source_type=SourceType.GROUP,
            external_id="club123",
            name="Аналитика F4",
            is_active=True,
        )
        db.add(source)
        await db.flush()
        row = AIAnalytics(
            tenant_id=source.tenant_id,
            source_id=source.id,
            prompt_text="PRIVATE_PROMPT",
            summary_data={"analysis_title": TITLE, "analysis_summary": SUMMARY, "raw": "PRIVATE_RAW"},
        )
        db.add(row)
        await db.flush()
        return row


@pytest.fixture
async def client(workspace):
    async with AsyncClient(transport=ASGITransport(app=create_application()), base_url="http://testserver") as http:
        http.cookies.set("session", session_cookie(workspace.user, workspace.tenants[0].id), domain="testserver.local")
        yield http


def task_url(key):
    return f"/web/tasks/new?origin=analytics&origin_id={key}&boundary=cloud"


async def test_authorized_handoff_and_recheck(client, analysis):
    href = f"/web/analytics/{analysis.id}"
    link = task_url(analysis.id)
    response = await client.get(link)
    assert response.status_code == 200
    draft = BeautifulSoup(response.text, "html.parser")
    assert draft.select_one(".task-editor-origin a")["href"] == href
    fields = {
        el["name"]: el["value"]
        for el in draft.select("form[data-task-editor] input[name]")
        if el["name"] in ("origin", "origin_id", "boundary", "_csrf")
    }
    assert fields["origin"] == "analytics" and fields["origin_id"] == str(analysis.id)
    payload = dict(fields, title="Проверить вывод", description="Сравнить", intent="save")
    response = await client.post("/web/tasks/new", data=payload)
    assert response.status_code == 303
    async with async_session_maker() as db, db.begin():
        task = (await db.scalars(select(Task).where(Task.tenant_id == analysis.tenant_id))).one()
        assert task.description_encrypted == f"Сравнить\n\n{href}"
        await db.execute(
            update(Source).where(Source.id == analysis.source_id).values(is_active=False, lane_private=True)
        )
    assert (await client.post("/web/tasks/new", data=payload)).status_code == 404
    assert (await client.get(link)).status_code == 404
    stale = await client.post(
        "/web/chat",
        data={"_csrf": fields["_csrf"], "context_type": "analytics", "context_id": analysis.id, "boundary": "cloud"},
        headers={"Accept": "application/json"},
    )
    assert stale.status_code == 404
    page = await client.get(href)
    assert page.status_code == 200 and "origin=analytics" not in page.text
    assert 'data-context-type="analytics"' not in page.text


async def test_server_context_and_denied_selectors(workspace, analysis, client):
    key = analysis.id
    params = dict(context_type="analytics", context_id=key, boundary="cloud", context_title="forged")
    response = await client.get("/web/chat", params=params, headers={"Accept": "application/json"})
    assert response.status_code == 200
    ctx = response.json()["scoped_context"]
    assert ctx["title"] == TITLE and ctx["excerpt"] == SUMMARY
    assert ctx["ref"] == f"analytics:{key}" and ctx["boundary"] == "cloud"
    assert "PRIVATE_" not in str(ctx)
    assert build_context_cards(ctx)[0]["authoritative_url"] == f"/web/analytics/{key}"
    for index, boundary, target in ((1, "cloud", key), (0, "company", key), (0, "cloud", 2147483647)):
        with workspace.scope(index):
            with pytest.raises(HTTPException) as exc:
                await resolve_context("analytics", target, boundary)
            assert exc.value.status_code == 404
            with pytest.raises(PlannerUnavailable):
                await quick_origin(origin="analytics", origin_id=target, boundary=boundary)
    with workspace.scope(grants=frozenset()):
        with pytest.raises(PermissionError):
            await quick_origin(origin="analytics", origin_id=key)
        with pytest.raises(HTTPException):
            await resolve_context("analytics", key, "cloud")
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(TenantUser)
            .where(TenantUser.tenant_id == analysis.tenant_id, TenantUser.user_id == workspace.user.id)
            .values(is_active=False)
        )
    with workspace.scope():
        with pytest.raises(HTTPException):
            await resolve_context("analytics", key, "cloud")
        with pytest.raises(PermissionError):
            await quick_origin(origin="analytics", origin_id=key)


async def test_viewer_has_no_actions(workspace, client, analysis):
    client.cookies.clear()
    client.cookies.set("session", session_cookie(workspace.other_user, analysis.tenant_id), domain="testserver.local")
    page = await client.get(f"/web/analytics/{analysis.id}")
    assert page.status_code == 200
    assert "origin=analytics" not in page.text and 'data-context-type="analytics"' not in page.text
    assert (await client.get(task_url(analysis.id))).status_code == 403


async def test_detail_dock_keyboard(client, analysis):
    href = f"/web/analytics/{analysis.id}"
    posts = []

    async def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if req.method == "POST":
            posts.append(url.path)
        if (
            url.hostname != "testserver"
            or req.method != "GET"
            or not (url.path == href or url.path.startswith("/static/"))
        ):
            return await route.abort()
        result = await client.get(req.url)
        await route.fulfill(status=result.status_code, content_type=result.headers["content-type"], body=result.content)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = await browser.new_page()
        page.set_default_timeout(3500)
        await page.route("**/*", serve)
        response = await page.goto("http://testserver" + href)
        assert response.status == 200
        button = page.locator('[data-ask-agent-trigger][data-context-type="analytics"]')
        link = page.get_by_role("link", name="Создать задачу", exact=True)
        assert await link.get_attribute("href") == task_url(analysis.id)
        dock = page.locator("[data-chat-dock]")
        for width in (360, 1280):
            await page.set_viewport_size({"width": width, "height": 800})
            for mode in ("light", "dark"):
                await page.evaluate("mode => window.AppTheme.setMode(mode)", mode)
                for control in (link, button):
                    assert await control.is_visible()
                    assert await control.evaluate("el => el.getBoundingClientRect().right <= innerWidth")
                await button.press("Enter")
                await dock.wait_for(state="visible")
                assert await dock.locator("[data-dock-chip-type]").inner_text() == "Анализ:"
                assert await dock.locator("[data-dock-chip-title]").inner_text() == TITLE
                values = await dock.locator("form").evaluate("el => Object.fromEntries(new FormData(el))")
                assert values["context_type"] == "analytics" and values["context_id"] == str(analysis.id)
                assert values["boundary"] == "cloud" and not values["text"] and not values["draft_context"]
                await dock.locator("[data-dock-remove-chip]").click()
                assert not await dock.locator("[data-dock-input-id]").input_value()
                await page.keyboard.press("Escape")
                await dock.wait_for(state="hidden")
        assert not posts
        await browser.close()
