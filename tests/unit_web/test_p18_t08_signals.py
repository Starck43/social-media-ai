"""Browser-folder entry points, private live incidents and reviewed chat drafts."""

from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from tests.shared.browser_folder_fixtures import ORIGIN, PICKER, Progress
from tests.shared.settings_layout_fixtures import ROOT, environment
from tests.unit_web.test_connection_settings_attention import settings_context
from tests.unit_web.test_p20_t08_chat_workspace import _build_jinja_env, _chat_page_context
from tests.unit_web.test_p22_t165_search_pauses import dashboard

__source_only__ = True
SITE = "https://today.invalid"
PAUSE = {
    "task_id": 42,
    "folder_id": "bb432296-f17d-40d4-962b-99801fb77269",
    "incident_id": "5de94196-6e71-4dd5-a4ea-8461ebb8f72b",
    "processed": 27,
}


def test_one_local_entry_offers_browser_and_keeps_desktop_gated():
    html = environment().get_template("web/settings.html").render(**settings_context())
    doc = BeautifulSoup(html, "html.parser")
    (card,) = doc.select("#conn-ws-local_gateway")
    assert card["data-connector-category"] == "drive"
    assert card.select_one("h3").get_text(strip=True) == "Локальный диск"
    assert card.select_one('button[data-source-connect="local_gateway"][data-dialog-open="source-connect-dialog"]')
    ctx = settings_context()
    local = next(row for row in ctx["connections"] if row["platform"] == "local_gateway")
    ctx.update(card=local, service_state="unavailable", source_connect="local_gateway", settings_dialog=True)
    detail = environment().get_template("web/_source_connect_card.html")
    card = BeautifulSoup(detail.render(**ctx), "html.parser")
    (button,) = card.select("button[data-browser-folder]")
    assert button["type"] == "button" and not card.select('a[href*="/web/browser-folders"]')
    assert "Через приложение" in card.get_text() and "пока недоступен" in card.get_text()
    assert not card.select("input, form")
    local["plan_allowed"] = False
    assert "data-browser-folder" not in detail.render(**ctx)


@pytest.mark.parametrize("width,theme", [(360, "dark"), (1440, "light")])
def test_live_incident_recovery_and_scope(width, theme):
    alerts = [PAUSE, PAUSE]
    doc = dashboard()
    visible = {"user_id": 101, "workspace_id": 7}

    def serve(route):
        url = urlsplit(route.request.url)
        if url.hostname != "today.invalid":
            return route.abort()
        if url.path.startswith("/static/"):
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        if url.path == "/web/notifications":
            return route.fulfill(
                json=dict(
                    context=visible,
                    notifications=[],
                    count=0,
                    complete=True,
                    has_more=False,
                    task_events_authorized=False,
                    browser_pauses=alerts,
                )
            )
        if url.path == "/web/browser-folders/status":
            assert url.query == "task_id=42"
            return route.fulfill(
                json={
                    "user_id": 101,
                    "tenant_id": 7,
                    "can_start": False,
                    "items": [{**PAUSE, "state": "paused"}],
                }
            )
        if url.path == "/web/":
            return route.fulfill(content_type="text/html", body=doc)
        return route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 800}, color_scheme=theme)
        page.set_default_timeout(3000)
        page.route("**/*", serve)
        page.goto(SITE + "/web/")
        page.evaluate("async () => { window.bell = notificationsBell('csrf', 7, 101); await bell.load(); }")
        banner = page.locator("[data-browser-pauses]")
        expect(banner).to_be_visible(timeout=1500)
        expect(banner).to_contain_text("Задача №42")
        expect(banner).to_contain_text("Обработано файлов: 27")
        button = banner.locator("button")
        expect(button).to_have_attribute("data-browser-folder", PAUSE["folder_id"])
        expect(button).to_have_attribute("data-browser-task", "42")
        assert banner.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert page.evaluate("bell.rows().map(r => [r.folder_id, r.task_id])") == [[PAUSE["folder_id"], 42]]
        button.click()
        expect(page.locator("[data-bf=progress]")).to_contain_text("в том браузере")
        expect(page.locator("[data-bf=choose]")).to_be_disabled()
        page.keyboard.press("Escape")
        expect(button).to_be_focused()
        assert len(page.context.pages) == 1
        page.evaluate("bell.filter='action'; bell.preferences.connections=false")
        assert page.evaluate("bell.rows().length") == 0
        expect(banner).to_be_visible()
        page.evaluate(
            "bell.preferences.connections=true; document.querySelector('[data-browser-pauses]').dataset.browserPauses='9'"
        )
        page.evaluate("bell.load()")
        expect(banner).to_be_hidden()
        alerts.clear()
        page.evaluate("bell.load()")
        assert page.evaluate("bell.badge()") == "0"
        alerts.append(PAUSE)
        visible["user_id"] = 111
        page.evaluate("bell.load()")
        assert page.evaluate("bell.contextChanged && !bell.rows().length")
        browser.close()


def test_folder_excerpt_requires_the_same_chat_and_never_auto_sends():
    doc = (
        _build_jinja_env()
        .get_template("web/chat.html")
        .render(
            **_chat_page_context(conversation={"available": True, "value": "task:42", "task_id": 42, "kind": "task"})
        )
    )
    progress = Progress(task_id=42, user_id=1, tenant_id=1, csrf="csrf-token")
    posts = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.path.startswith("/web/browser-folders/"):
            return progress.route(route)
        if route.request.method == "POST":
            posts.append(url.path)
        if not route.request.url.startswith(ORIGIN + "/"):
            return route.abort()
        if url.path == "/web/chat":
            return route.fulfill(content_type="text/html", body=doc)
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        return route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page(viewport={"width": 360, "height": 780})
        page.context.route("**/*", serve)
        page.add_init_script(PICKER)
        page.set_default_timeout(4000)
        page.goto(ORIGIN + "/web/chat")
        assert page.locator('[aria-label="Найти на локальном диске"]').count() == 1
        page.evaluate(
            """async () => {
            window.chat = chatApp();
            chat.$refs = {input: document.getElementById('chat-message-input')};
            chat.$nextTick = fn => requestAnimationFrame(fn);
            chat.$refs.input.value = 'Сравни';
            await write('private.txt', 'согласованный фрагмент');
            chat.openBrowserFolder();
        }"""
        )
        page.locator("[data-bf=choose]").click()
        expect(page.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
        draft = page.locator("#chat-message-input")
        for changed in (True, False):
            page.locator("[data-bf=query]").fill("фрагмент")
            page.locator("[data-bf=query]").press("Enter")
            button = page.get_by_text("Вставить фрагмент в черновик")
            expect(button).to_be_visible()
            expect(draft).to_have_value("Сравни")
            if changed:
                page.evaluate("chat.conversation.value = 'task:43'")
            button.click()
            if changed:
                expect(page.locator("[data-bf=notice]")).to_contain_text("из этого чата")
                page.evaluate("chat.conversation.value = 'task:42'")
        expect(page.locator("[data-bf=matches]")).to_contain_text("вставлен")
        content = draft.input_value()
        assert content.startswith("Сравни") and content.count("согласованный фрагмент") == 1
        assert "private.txt" not in content and not posts
        assert progress.calls == ["start", "complete"] and len(page.context.pages) == 1
        browser.close()
