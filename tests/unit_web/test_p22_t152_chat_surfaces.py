"""Today has separate object and page chat entry points; exercise their rendered UI."""

from os import environ
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.unit_web.test_p20_t08_chat_workspace import ROOT, _build_jinja_env, _chat_page_context

__source_only__ = True


@pytest.mark.parametrize("width,height,touch", [(390, 844, True), (844, 390, True), (1440, 900, False)])
def test_today_page_drawer_and_task_chat(width, height, touch):
    env = _build_jinja_env()
    ctx = _chat_page_context(
        section="dashboard",
        can_open_chat=True,
        today={
            "workspace_id": 1,
            "by_key": {
                "today_plan": {
                    "items": [
                        {
                            "id": 17,
                            "item_key": "task:17",
                            "href": "/web/tasks/17",
                            "title": "Проверить смету",
                            "canonical": True,
                            "can_delegate": True,
                        },
                    ]
                }
            },
        },
        today_dock={
            "title": "Сегодня",
            "context_type": "page",
            "boundary": "cloud",
            "suggestions": [{"label": "Дела дня", "prompt": "Какие дела на сегодня?"}],
        },
    )
    html = env.get_template("web/dashboard.html").render(**ctx)
    posts, frames = [], []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.hostname != "fixture.test":
            return route.abort()
        if route.request.method != "GET":
            posts.append(url.path)
            return route.abort()
        if url.path == "/web/":
            return route.fulfill(content_type="text/html; charset=utf-8", body=html)
        if url.path == "/web/chat":
            frames.append(parse_qs(url.query))
            return route.fulfill(content_type="text/html", body="<main>Task chat fixture</main>")
        if url.path.startswith("/static/"):
            asset = ROOT / "app" / url.path.lstrip("/")
            if asset.is_file():
                return route.fulfill(path=asset)
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=environ.get("T150_CHROMIUM_BIN"))
        page = browser.new_page(viewport={"width": width, "height": height}, has_touch=touch, reduced_motion="reduce")
        safe = {"top": 31, "right": 46, "bottom": 34, "left": 21} if touch else {}
        if safe:
            page.context.new_cdp_session(page).send("Emulation.setSafeAreaInsetsOverride", {"insets": safe})
        page.route("**/*", serve)
        page.goto("http://fixture.test/web/")
        task = page.get_by_role("link", name="Поручить агенту: Проверить смету")
        task.click()
        expect(page.locator("#task-chat-drawer")).to_be_visible()
        expect(page.frame_locator("[data-task-chat-frame]").locator("main")).to_have_text("Task chat fixture")
        assert frames == [{"conversation": ["task:17"], "embedded": ["1"]}]
        expect(page.locator("#chat-dock-drawer")).not_to_be_visible()
        page.get_by_role("button", name="Закрыть разговор по задаче").click()
        expect(task).to_be_focused()
        page.get_by_role("link", name="Перейти в чат", exact=True).click()
        drawer = page.locator("#chat-dock-drawer")
        field = drawer.locator("textarea")
        send = drawer.get_by_role("button", name="Отправить в чат")
        if safe:
            assert drawer.evaluate(
                "e => ['Top','Right','Bottom','Left'].map(k => parseFloat(getComputedStyle(e)['padding'+k]))"
            ) == list(safe.values())
            for control in (drawer.locator("[data-chat-dock-close]"), send, field):
                control.scroll_into_view_if_needed()
                rect = control.bounding_box()
                assert rect["x"] >= safe["left"] and rect["x"] + rect["width"] <= width - safe["right"] + 1
                assert rect["y"] >= safe["top"] and rect["y"] + rect["height"] <= height - safe["bottom"] + 1
        expect(drawer.locator("[data-dock-chip-title]")).to_have_text("Сегодня")
        expect(drawer.locator("[data-dock-input-conversation]")).to_have_value("")
        expect(drawer.locator("[data-dock-open-full]")).to_have_attribute("href", "/web/chat")
        expect(send.locator("svg")).to_have_count(1)
        if touch:
            expect(drawer.get_by_role("button", name="Закрыть панель агента")).to_be_focused()
        else:
            expect(field).to_be_focused()
        expect(drawer.locator("[data-dock-messages]")).to_have_css("border-top-width", "0px")
        assert field.bounding_box()["height"] >= 72
        msg = drawer.locator("[data-dock-messages]").bounding_box()
        assert msg["height"] < field.bounding_box()["height"]
        if height > width:
            assert field.bounding_box()["y"] < height * 0.65
        drawer.get_by_role("button", name="Дела дня").click()
        expect(field).to_have_value("Какие дела на сегодня?")
        expect(field).to_be_focused()
        expect(field).to_have_css("outline-style", "none")
        assert drawer.locator("form").evaluate("e => e.matches(':focus-within')")
        assert send.bounding_box()["width"] == (44 if touch else 38)
        assert posts == []
        browser.close()
