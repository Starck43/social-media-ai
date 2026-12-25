"""The actual chat template, CSS and Alpine app on a DB-free synthetic /chat."""

import re
from os import environ
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.unit_web.test_p20_t08_chat_workspace import _build_jinja_env, _chat_page_context

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "width,height,theme", [(375, 812, "light"), (390, 844, "dark"), (844, 390, "light"), (1440, 900, "light")]
)
def test_context_at_composer_and_commands(width, height, theme):
    alpine = Path(environ.get("T150_ALPINE_JS", "/nonexistent/alpine.js"))
    if not alpine.is_file():
        pytest.skip("Set T150_ALPINE_JS to Alpine 3.14.1 as pinned in base.html")
    template = _build_jinja_env().get_template("web/chat.html")
    html = template.render(
        **_chat_page_context(
            can_select_chat_model=True,
            messages=[
                {"role": "user", "id": i, "content": f"Long synthetic conversation item {i}"} for i in range(1, 121)
            ],
            mobile_nav=[
                SimpleNamespace(key=k, label=k, href="/chat", icon="chat")
                for k in ("dashboard", "tasks", "chat", "communications")
            ],
        )
    )
    posts = []
    errors = []

    def serve(route):
        req = route.request
        u = urlparse(req.url)
        if req.method != "GET":
            posts.append((u.path, req.method))
            return route.abort()
        if "alpinejs@" in u.path:
            return route.fulfill(path=alpine, content_type="application/javascript")
        if u.netloc != "fixture.test":
            # No live vendor/provider calls. Fixtures are plain text, not Markdown.
            return route.fulfill(
                content_type="application/javascript",
                body="window.tailwind={};window.marked={setOptions(){},parse:s=>s};",
            )
        if u.path == "/chat":
            return route.fulfill(content_type="text/html; charset=utf-8", body=html)
        if u.path.startswith("/static/"):
            asset = ROOT / "app" / u.path.lstrip("/")
            return route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=404)
        if u.path == "/web/notifications/preferences":
            return route.fulfill(json={"user_id": 1, "preferences": {"popup": False}})
        return route.fulfill(json={"tasks": [], "decisions": [], "materials": [], "runs": [], "notifications": []})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=environ.get("T150_CHROMIUM_BIN"))
        page = browser.new_page(viewport={"width": width, "height": height}, has_touch=width < 1200, color_scheme=theme)
        safe = {"top": 31, "right": 29, "bottom": 34, "left": 21} if width == 375 else {}
        if safe:
            page.context.new_cdp_session(page).send("Emulation.setSafeAreaInsetsOverride", {"insets": safe})
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.add_init_script(
            f"sessionStorage.setItem('chat.workspace.panel','open');localStorage.setItem('theme','{theme}')"
        )
        page.route("**/*", serve)
        page.goto("http://fixture.test/chat")
        panel = page.locator("#chat-workspace-panel")
        composer = page.locator("#chat-message-input")
        commands = page.locator("#chat-quick-commands")
        shortcut = page.get_by_role("button", name="Контекст", exact=True)
        command_toggle = page.get_by_role("button", name="Команды", exact=True)
        expect(page.locator(".chat-row-user .chat-bubble-user .whitespace-pre-wrap").last).to_have_text(
            "Long synthetic conversation item 120"
        )
        expect(page.locator("[data-chat-dock-toggle]")).to_have_count(0)
        title = page.locator("#page-heading").bounding_box()
        badge = page.locator("#chat-main-status .ui-badge").bounding_box()
        assert (
            badge["x"] >= title["x"] + title["width"]
            and abs((title["y"] + title["height"] / 2) - (badge["y"] + badge["height"] / 2)) < 8
        )
        expect(page.locator(".shell-page-heading [data-chat-model]")).to_have_count(0)
        messages = page.locator(".chat-messages")
        for prop, value in [
            ("background-color", "rgba(0, 0, 0, 0)"),
            ("border-top-width", "0px"),
            ("padding-left", "0px"),
        ]:
            expect(messages).to_have_css(prop, value)
        if width >= 1200:
            expect(panel).to_be_visible()
            assert not panel.evaluate("e => e.matches(':modal')")
            expect(shortcut).not_to_be_visible()
            expect(commands).to_be_visible()
            header_toggle = page.locator("#page-actions .chat-panel-tab")
            header_toggle.click()
            expect(panel).not_to_be_visible()
            header_toggle.press("Enter")
            expect(panel).to_be_visible()
            expect(panel).to_be_focused()
            assert not panel.evaluate("e => e.matches(':modal')")
            assert posts == []
            assert not errors, errors
            browser.close()
            return
        expect(panel).not_to_be_visible()
        expect(page.locator("#page-actions")).to_be_hidden()
        for name in ("Параметры чата", "Очистить чат"):
            expect(page.get_by_role("button", name=name, exact=True)).to_have_count(1)
        page.get_by_role("button", name="Параметры чата", exact=True).click()
        params = page.get_by_role("dialog", name="Параметры чата пространства")
        expect(params).to_be_visible()
        params.get_by_role("button", name="Отмена").click()
        page.get_by_role("button", name="Очистить чат", exact=True).click()
        confirm = page.get_by_role("dialog", name="Очистить историю диалога?")
        expect(confirm).to_be_visible()
        confirm.locator("[data-confirm-cancel]").click()
        assert posts == []
        expect(shortcut).to_have_css("font-size", "12px")
        assert shortcut.bounding_box()["height"] >= 44
        shell = page.locator("#page-content")
        padding = shell.evaluate("e => parseInt(getComputedStyle(e).paddingBottom)")
        assert padding == (64 if height > width else 0) + safe.get("bottom", 0)
        expect(commands).not_to_be_visible()
        composer.fill("Не отправлять. Черновик")
        expect(composer).to_have_css("outline-style", "none")
        shortcut.scroll_into_view_if_needed()
        before = shell.evaluate("el => el.scrollTop")
        assert before > height
        shortcut.click()
        expect(panel).to_be_visible()
        assert panel.evaluate("e => e.matches(':modal')")
        if safe:
            panel.evaluate(
                "async e => { e.getBoundingClientRect(); await Promise.all(e.getAnimations().map(a => a.finished)); }"
            )
            padding_sides = panel.evaluate(
                """e => ['Top','Right','Bottom','Left'].map(k => parseFloat(getComputedStyle(e)['padding'+k]))"""
            )
            assert padding_sides == list(safe.values())
            heading = panel.locator(".chat-panel-heading").bounding_box()
            assert heading["y"] >= safe["top"] and heading["x"] >= safe["left"]
            assert heading["x"] + heading["width"] <= width - safe["right"] + 1
        assert panel.get_by_role("tab").count() == 4
        tabs = panel.get_by_role("tablist").bounding_box()
        service = panel.get_by_role("link", name="Подключить или проверить сервис").bounding_box()
        assert service["y"] - tabs["y"] - tabs["height"] >= 8
        assert panel.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        page.evaluate("document.getElementById('chat-message-input').focus()")
        assert panel.evaluate("e => e.contains(document.activeElement)")
        page.keyboard.press("Tab")
        assert panel.evaluate("e => e.contains(document.activeElement)")
        page.keyboard.press("Escape")
        expect(panel).not_to_be_visible()
        expect(shortcut).to_be_focused()
        expect(composer).to_have_value("Не отправлять. Черновик")
        assert abs(shell.evaluate("el => el.scrollTop") - before) <= 2
        shortcut.press("Enter")
        panel.get_by_role("button", name="Закрыть рабочий контекст").click()
        expect(shortcut).to_be_focused()
        shortcut.click()
        panel.get_by_role("button", name="Что дальше?").click()
        expect(panel).not_to_be_visible()
        expect(composer).to_be_focused()
        expect(composer).to_have_value(re.compile(r"Не отправлять. Черновик\n\nПредложи следующий шаг"))
        command_toggle.click()
        expect(commands).to_be_visible()
        help_button = commands.locator('[data-quick-action="help"]')
        assert help_button.bounding_box()["height"] >= 44
        help_button.click()
        expect(composer).to_have_value(re.compile("/help"))
        command_toggle.click()
        expect(commands).not_to_be_visible()
        shortcut.click()
        page.set_viewport_size({"width": 1280, "height": 800})
        expect(shortcut).to_be_hidden()
        expect(panel).to_be_visible()
        assert not panel.evaluate("e => e.matches(':modal')")
        page.set_viewport_size({"width": width, "height": height})
        expect(panel).not_to_be_visible()
        expect(composer).to_have_value(re.compile("Не отправлять.*", re.S))
        assert posts == []
        assert not errors, errors
        browser.close()
