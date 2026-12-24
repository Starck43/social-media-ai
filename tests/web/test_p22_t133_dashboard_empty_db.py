"""Signed Today routes and native Chromium on an isolated, migrated PostgreSQL fixture."""

import os
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from sqlalchemy import select, update

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.hashing import get_password_hash
from app.main import create_application
from app.models import Platform, Source, TenantUser, User
from app.models.planner import Task, today_result_reads
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.workspace.today import TodayRepository, record_actor_item_state
from app.types import PlatformType, SourceType
from tests.support.schema_guard import require_isolated_schema
from tests.web.test_p22_t132_dashboard_db import local_http, login, submit_from_page, workspace  # noqa: F401
from tests.web.test_p22_t132_feed_db import _record

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_first_steps_in_new_selected_workspace_with_other_authorized_work(workspace, monkeypatch):
    from playwright.async_api import async_playwright, expect

    require_isolated_schema()
    home, other = workspace.tenants
    actor, reader = workspace.user, workspace.other_user
    password = "only-t133-isolated-logins"
    now = datetime.now(timezone.utc)
    # Simulated encrypted-vault *metadata result*. No real credentials or VK
    # calls; dashboard still performs the real current-scope source/owner reads.
    personal = AsyncMock(
        return_value=[SimpleNamespace(platform="vk", state="reauth", can_connect=True, needs_action=True)]
    )
    monkeypatch.setattr(TodayRepository, "personal_connections_overview", personal)
    agent_prompts = []

    async def fake_handle_web_message(text, **kwargs):
        agent_prompts.append(text)
        return "Помог создать задачу"

    monkeypatch.setattr("app.agent.runtime.handle_web_message", fake_handle_web_message)
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(User).where(User.id.in_([actor.id, reader.id])).values(hashed_password=get_password_hash(password))
        )
        vk = await db.scalar(select(Platform.id).where(Platform.platform_type == PlatformType.VK))
        # Initially this workspace uses only service credentials, so the
        # current viewer's unrelated expired personal token is not relevant.
        source = Source(
            tenant_id=other.id,
            platform_id=vk,
            name="T133 fixture source",
            external_id="t133-local-fixture",
            source_type=SourceType.GROUP,
            params={"mode": "pull"},
            is_active=True,
        )
        db.add(source)
        await db.flush()
        source_id = source.id

    with monkeypatch.context() as m:
        m.setattr(settings, "ENVIRONMENT", "development")
        app = create_application()

    async with local_http(app) as base, async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        stale_personal_key = f"attention:personal_conn:{home.id}:{actor.id}:vk:reauth"
        try:
            record_actor_item_state(actor.id, home.id, stale_personal_key, "dismiss")
            context = await browser.new_context(
                base_url=base, viewport={"width": 1440, "height": 900}, service_workers="block"
            )
            await context.route(re.compile(r"^(?!" + re.escape(base) + r"(?:/|$))"), lambda route: route.abort())
            context.set_default_timeout(7000)
            client = context.request
            page = await context.new_page()
            only = page.locator("[data-today-onboarding-only]")
            brief = page.locator('[data-today-section="brief"]')
            attention = page.locator('[data-today-section="attention"]')
            warning = page.get_by_text("ВКонтакте · токен истёк", exact=True)
            abroad = page.locator("[data-today-other-workspaces]")
            posts = []
            page.on("request", lambda request: posts.append(request.url) if request.method == "POST" else None)

            async def select_workspace(space, csrf):
                selected = await client.post(
                    "/web/workspaces/select", form={"_csrf": csrf, "tenant_id": space.id}, max_redirects=0
                )
                assert selected.status in {302, 303}
                assert (await page.goto("/web/")).status == 200

            csrf = await login(context, actor, password)
            await select_workspace(home, csrf)
            await expect(only).to_have_attribute("data-workspace-id", str(home.id))
            create = only.get_by_role("link", name="Создать задачу")
            agent_cta = only.get_by_role("button", name="Поручить агенту")
            await expect(create).to_have_attribute("href", "/web/tasks/new")
            await expect(only.get_by_role("link", name="Подключить источник")).to_have_count(0)
            for w, h in ((1440, 900), (390, 844)):
                await page.set_viewport_size({"width": w, "height": h})
                for theme in ("light", "dark"):
                    await page.evaluate("(mode) => window.AppTheme.setMode(mode)", theme)
                    assert await page.evaluate("window.AppTheme.isDark") is (theme == "dark")
                    await expect(create).to_be_visible()
                    await expect(agent_cta).to_be_visible()
                    await expect(brief).to_have_count(0)
                    await expect(attention).to_have_count(0)
                    await expect(abroad).to_have_count(0)
                    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert not posts
            for path in ("/web/tasks/new", "/web/sources", "/web/settings?tab=connections"):
                assert (await client.get(path, max_redirects=0)).status == 200, path

            # Real onboarding button -> dock suggestion fills composer without sending -> free-form POST reaches agent.
            await agent_cta.click()
            drawer = page.locator("#chat-dock-drawer")
            await expect(drawer).to_be_visible()
            await expect(drawer.locator("[data-dock-chip-title]")).to_have_text("Новая задача")
            await drawer.locator("[data-dock-suggestion]").first.click()
            composer = drawer.locator("[data-dock-input]")
            await expect(composer).to_have_value(re.compile(r"Мониторинг соцсетей|Помоги создать задачу"))
            assert not agent_prompts
            await composer.fill("Помоги создать задачу: мониторинг отзывов за неделю")
            async with page.expect_response(
                lambda r: r.request.method == "POST" and urlsplit(r.url).path == "/web/chat"
            ) as chat_response:
                await drawer.locator("[data-dock-send]").click()
            assert (await chat_response.value).status == 200
            await expect(
                drawer.get_by_text("Помоги создать задачу: мониторинг отзывов за неделю", exact=True)
            ).to_be_visible()
            assert len(agent_prompts) == 1
            assert "Новая задача" in agent_prompts[0] and "мониторинг отзывов за неделю" in agent_prompts[0]
            assert "page_context=new_task" in (await drawer.locator("[data-dock-open-full]").get_attribute("href"))
            await page.keyboard.press("Escape")
            posts.clear()

            with workspace.scope(1):
                urgent = await task_service.create(
                    CreateTask(
                        title="T133 foreign urgent",
                        priority="critical",
                        due_at=now - timedelta(hours=2),
                        visibility="workspace",
                    )
                )
                recurring = await task_service.create(
                    CreateTask(
                        title="T133 foreign completed schedule",
                        priority="critical",
                        due_at=now - timedelta(hours=3),
                        visibility="workspace",
                    )
                )
            run_id = await _record(
                SimpleNamespace(tenant_id=other.id, id=recurring.id),
                actor,
                completions=[("done", "done", now - timedelta(minutes=3))],
                scheduled=True,
            )
            assert (await page.goto("/web/?scope=team")).status == 200
            await expect(only).to_have_attribute("data-workspace-id", str(home.id))
            priority = abroad.get_by_role("button", name=re.compile(r"^Просрочено: T133 foreign urgent"))
            await expect(priority).to_have_count(1)
            await expect(priority).to_be_visible()
            await expect(priority.locator("xpath=..")).to_have_attribute(
                "action", f"/web/today/tasks/{other.id}/{urgent.id}/open"
            )
            await expect(
                abroad.get_by_role("button", name=re.compile(r"^Просрочено: T133 foreign completed schedule"))
            ).to_have_count(0)
            row = abroad.locator(f'[data-fresh-run="{run_id}"]')
            await expect(row).to_contain_text(recurring.title)
            await expect(row.get_by_role("button", name="Просмотрено")).to_have_count(0)
            await expect(brief).to_have_count(0)
            await expect(warning).to_have_count(0)
            assert not posts
            # Real click: foreign open POST switches workspace, GET results verifies the selected run,
            # then the page script sends the explicit seen POST with task_id and CSRF.
            await row.locator("button.today-result-open-btn").click()
            await expect(page).to_have_url(re.compile(rf"/web/tasks/{recurring.id}/results\?run_id={run_id}$"))
            foreign_view = page.locator(f'[data-task-results-view][data-results-task-id="{recurring.id}"]')
            await expect(foreign_view).to_be_visible()
            await expect(foreign_view).to_have_attribute("data-results-selected-run", str(run_id))
            await expect(foreign_view).to_have_attribute("data-results-ack-state", "done")
            async with async_session_maker() as db:
                assert (
                    await db.scalar(
                        select(today_result_reads.c.run_id).where(
                            today_result_reads.c.tenant_id == other.id,
                            today_result_reads.c.user_id == actor.id,
                            today_result_reads.c.run_id == run_id,
                        )
                    )
                    == run_id
                )
                assert (
                    await db.scalar(select(Task.status).where(Task.tenant_id == other.id, Task.id == urgent.id))
                    == "todo"
                )
            await select_workspace(home, csrf)
            assert (await page.goto("/web/?scope=team")).status == 200
            await expect(row).to_have_count(0)
            await expect(only).to_have_attribute("data-workspace-id", str(home.id))
            await expect(priority).to_be_visible()  # read receipt cannot remove a real priority

            await select_workspace(other, csrf)
            await expect(brief).to_be_visible()
            overdue = page.locator('[data-agenda-group="overdue"]')
            await expect(overdue).to_contain_text(urgent.title)
            await expect(overdue).not_to_contain_text(recurring.title)
            await expect(warning).to_have_count(0)
            async with async_session_maker() as db, db.begin():
                await db.execute(
                    update(Source)
                    .where(Source.id == source_id, Source.tenant_id == other.id)
                    .values(owner_user_id=actor.id)
                )
            assert (await page.reload()).status == 200
            await expect(attention.get_by_text("ВКонтакте · токен истёк", exact=True)).to_be_visible()

            # After access is revoked, the same session must lose foreign
            # priority without turning the selected empty workspace into Team.
            await select_workspace(home, csrf)
            async with async_session_maker() as db, db.begin():
                await db.execute(
                    update(TenantUser)
                    .where(TenantUser.tenant_id == other.id, TenantUser.user_id == actor.id)
                    .values(is_active=False)
                )
            assert (await page.reload()).status == 200
            await expect(only).to_have_attribute("data-workspace-id", str(home.id))
            await expect(abroad).to_have_count(0)
            await expect(warning).to_have_count(0)

            signed_out = await client.post("/web/logout", form={"_csrf": csrf}, max_redirects=0)
            assert signed_out.status == 302
            csrf = await login(context, reader, password)
            assert (await page.goto("/web/")).status == 200
            await expect(page.locator("[data-home-next-step]")).to_have_count(0)
            await expect(page.locator('a[href="/web/tasks/new"]')).to_have_count(0)
            await expect(abroad).to_have_count(0)
            assert personal.await_count
        finally:
            record_actor_item_state(actor.id, home.id, stale_personal_key, "restore")
            await browser.close()
