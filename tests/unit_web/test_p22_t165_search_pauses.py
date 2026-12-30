"""Offline shell, scoped pause projection and personal reconnect controls."""

import os
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]
VK = dict(task_id=15, provider="vk", reconnect=True)
SUPPORT = dict(task_id=8, provider="telegram", reconnect=False)
LIMIT = dict(task_id=135, provider="vk", reconnect=False, limit=True)


def dashboard(*, embedded=False):
    env = Environment(
        loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True, extensions=["jinja2.ext.do"]
    )
    env.filters.update(ui_label=str, human_dt=lambda value, **kwargs: str(value or ""))
    return env.get_template("web/dashboard.html").render(
        request=NS(query_params={"embedded": "1"} if embedded else {}),
        user=NS(id=101, username="alice", has_admin_access=lambda: False),
        tenant=NS(id=7, name="Test"),
        perms=NS(can_manage_workspace=lambda _: False, can_open_chat=True),
        section="dashboard",
        csrf="fixture",
        workspaces=[],
        mobile_nav=[dict(key="dashboard", href="/web/", label="Сегодня")],
        today=NS(workspace_id=7),
        start_here_only=True,
        static_v=lambda path: "/static/" + path,
        url_for=lambda name, path: "/static/" + path,
    )


def test_public_summary_excludes_private_inputs_and_nonrenewable_credentials():
    from app.web.notifications import _pause_summary

    notice = NS(task_id=15, provider="vk", reason="reconnect", connection_id=35, query="private", error="secret")
    assert _pause_summary(notice) == VK
    cap = NS(task_id=135, provider="vk", reason="limit", connection_id=35, query="private")
    assert _pause_summary(cap) == LIMIT
    notice.connection_id = None
    assert _pause_summary(notice) == dict(VK, reconnect=False)
    notice.provider = "raw_failure"
    assert _pause_summary(notice) == dict(VK, provider="social", reconnect=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("user,workspace", [(14, 7), (101, 22)])
async def test_personal_oauth_refuses_a_switched_account_or_workspace(user, workspace):
    from app.web.connections import connection_authorize

    request = NS(
        headers={"X-Source-Reconnect": "1", "X-App-User": "101", "X-App-Workspace": "7"},
        state=NS(web_user=NS(id=user), tenant_id=workspace),
    )
    result = await connection_authorize(request, "vk", next="/web/sources#connect-vk")
    assert result.status_code == 409 and b"context_changed" in result.body


def test_embedded_pages_do_not_duplicate_pause_notices():
    assert "data-search-pauses" not in dashboard(embedded=True)
    assert "data-search-pauses" in dashboard()


@pytest.mark.parametrize("width,height", [(1440, 900), (360, 780), (844, 390)])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_pause_recovery_in_place(width, height, theme):
    doc = dashboard()
    notices = [VK, SUPPORT, LIMIT]
    context = {"workspace_id": 7, "user_id": 101}
    oauth = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "today.invalid":
            return route.abort()
        if url.path.startswith("/static/"):
            return route.fulfill(path=ROOT / "app" / url.path.lstrip("/"))
        if url.path == "/web/notifications":
            headers = route.request.headers
            assert headers["x-app-user"] == "101" and headers["x-app-workspace"] == "7"
            return route.fulfill(
                json=dict(
                    context=context,
                    notifications=[],
                    count=0,
                    complete=True,
                    has_more=False,
                    task_events_authorized=False,
                    search_pauses=notices,
                )
            )
        if url.path == "/connections/vk/authorize":
            oauth.append(route.request.headers)
            return route.fulfill(status=403, json={"error": "plan_denied"})
        if url.path == "/web/settings":
            assert route.request.headers["x-source-connect"] == "vk"
            return route.fulfill(
                content_type="text/html",
                body='<section data-connector-platform="vk" data-service-state="renew"></section>',
            )
        if url.path == "/web/":
            return route.fulfill(content_type="text/html", body=doc)
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(
            viewport={"width": width, "height": height},
            color_scheme=theme,
            has_touch=width < 1024,
            permissions=["clipboard-read", "clipboard-write"],
        )
        page.context.route("**/*", serve)
        page.goto("https://today.invalid/web/?filter=keep")
        # Exercise the actual controller without loading Alpine or other CDN scripts.
        page.evaluate(
            """async () => {
            window.bell = notificationsBell('fixture', 7, 101);
            await bell.load();
        }"""
        )
        assert page.evaluate("document.documentElement.classList.contains('dark')") == (theme == "dark")
        banner = page.locator("main [data-search-pauses]")
        expect(banner).to_be_visible(timeout=1500)
        expect(banner).to_contain_text("Поиск по расписанию приостановлен")
        launcher = page.locator("button[data-search-pauses]:visible")
        expect(launcher).to_have_count(1)
        assert launcher.evaluate(
            """el => {
            const box = el.getBoundingClientRect();
            const nav = document.querySelector('.work-mobile-nav').getBoundingClientRect();
            return box.top >= 0 && box.left >= 0 && box.right <= innerWidth && box.bottom <= innerHeight &&
                (!nav.width || box.right <= nav.left || box.bottom <= nav.top) &&
                el.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
        }"""
        )
        if width > 1024:
            page.locator("[data-sidebar-collapse]").click()
            expect(page.locator(".shell-sidebar button[data-search-pauses]")).to_be_visible()
        else:
            assert launcher.bounding_box()["y"] > height / 2
        launcher.focus()
        page.keyboard.press("Enter")
        dialog = page.locator("#search-pauses-dialog")
        expect(dialog).to_be_visible()
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
        expect(dialog).to_contain_text("Telegram")
        copy_button = dialog.get_by_role("button", name="Скопировать обращение")
        copy_button.click()
        copied = page.evaluate("navigator.clipboard.readText()")
        assert "№8" in copied and "Telegram" in copied and "№15" not in copied and "№135" not in copied
        page.keyboard.press("Escape")
        expect(launcher).to_be_focused()
        banner.get_by_role("button", name="Войти в VK заново").click()
        connect = page.locator("#source-connect-dialog")
        expect(connect).to_contain_text("недоступно на вашем тарифе")
        assert len(oauth) == 1 and oauth[0]["x-app-user"] == "101" and oauth[0]["x-app-workspace"] == "7"
        page.keyboard.press("Escape")
        expect(banner.get_by_role("button", name="Войти в VK заново")).to_be_visible()
        assert page.url.endswith("/web/?filter=keep")
        notices.remove(VK)
        page.evaluate("bell.load()")
        expect(banner.get_by_role("button", name="Войти в VK заново")).to_have_count(0)
        expect(banner.get_by_role("button", name="Как обратиться в поддержку")).to_be_visible()
        notices.remove(SUPPORT)
        page.evaluate("bell.load()")
        expect(banner).to_contain_text("Достигнут лимит объёма")
        expect(banner.get_by_role("button")).to_have_count(0)
        expect(banner.get_by_role("link", name="Открыть задачу №135 (VK)")).to_have_attribute(
            "href", "/web/tasks/135?edit=1#task-queries"
        )
        launcher.click()
        expect(dialog).to_contain_text("Уточните поисковые фразы")
        expect(dialog.get_by_role("button", name="Скопировать обращение")).to_have_count(0)
        expect(dialog.get_by_role("button", name="Войти в VK заново")).to_have_count(0)
        task_link = dialog.get_by_role("link", name="Открыть задачу №135 (VK)")
        expect(task_link).to_have_attribute("href", "/web/tasks/135?edit=1#task-queries")
        if width == 1440 and theme == "light":
            from tests.unit_web.test_p22_t135_task_context import render

            task_doc = render(task_overrides={"plan_values": {"task_type": "social", "platforms": ["vk"]}})
            page.context.route(
                "https://today.invalid/web/tasks/135?edit=1*",
                lambda route: route.fulfill(content_type="text/html", body=task_doc),
            )
            with page.expect_popup() as opened:
                task_link.click()
            expect(opened.value.locator("textarea#task-queries")).to_be_editable()
            opened.value.close()
        notices[:] = [{**LIMIT, "progress": "Не подтверждено · сохранено 2 · Дневной лимит исчерпан"}]
        page.evaluate("bell.load()")
        expect(banner).to_contain_text("Поиск приостановлен")
        expect(banner).to_contain_text("Дневной лимит исчерпан")
        expect(dialog).to_contain_text("сохранено 2")
        expect(dialog.get_by_text("Достигнут лимит объёма", exact=False)).to_be_hidden()
        expect(task_link).to_have_attribute("href", "/web/tasks/135?tab=manage")
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
        context["workspace_id"] = 9
        page.evaluate("bell.load()")
        expect(banner).to_be_hidden()
        expect(launcher).to_have_count(0)
        expect(dialog).not_to_contain_text("№8")
        expect(dialog.locator("a")).to_have_count(0)
        browser.close()
