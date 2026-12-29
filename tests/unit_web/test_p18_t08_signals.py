"""Browser-folder entry points, private live incidents and reviewed chat drafts."""

from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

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
    (button,) = card.select('a[href="/web/browser-folders"]')
    assert button["target"] == "_blank" and "noopener" in button["rel"]
    assert "Через приложение" in card.get_text() and "пока недоступен" in card.get_text()
    assert not card.select("input, form")
    local["plan_allowed"] = False
    assert "/web/browser-folders" not in detail.render(**ctx)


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
        dest = "/web/browser-folders?folder_id=" + PAUSE["folder_id"] + "&task_id=42"
        expect(banner.locator("a")).to_have_attribute("href", dest)
        assert banner.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert page.evaluate("bell.rows().map(r => r.destination)") == [dest]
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
    posts = []

    def serve(route):
        url = urlsplit(route.request.url)
        if route.request.method == "POST":
            posts.append(url.path)
        if url.hostname != "today.invalid":
            return route.abort()
        if url.path == "/web/chat":
            return route.fulfill(content_type="text/html", body=doc)
        if url.path == "/web/browser-folders":
            return route.fulfill(content_type="text/html", body="<body>Folder</body>")
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        return route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page(viewport={"width": 360, "height": 780})
        page.context.route("**/*", serve)
        page.set_default_timeout(3000)
        page.goto(SITE + "/web/chat")
        assert page.locator('[aria-label="Найти на локальном диске"]').count() == 1
        page.evaluate("""() => {
            window.chat = chatApp();
            chat.$refs = {input: document.getElementById('chat-message-input')};
            chat.$nextTick = fn => requestAnimationFrame(fn);
            chat.$refs.input.value = 'Сравни';
        }""")
        with page.expect_popup() as new_tab:
            page.evaluate("chat.openBrowserFolder()")
        folder = new_tab.value
        folder.wait_for_load_state()
        assert folder.url == SITE + "/web/browser-folders?draft=1&task_id=42"
        folder.evaluate("""() => {
            window.send = fields => opener.postMessage({type:'browser-folder-draft', user_id:1, tenant_id:1,
                task_id:42, text:'согласованный фрагмент', ...fields}, location.origin);
            window.addEventListener('message', e => { if (e.data.type === 'browser-folder-draft-accepted') window.ok = true; });
            send({user_id:2}); send({tenant_id:2}); send({task_id:null}); send({text:'X'.repeat(481)});
            send({});
        }""")
        folder.wait_for_function("window.ok", timeout=2500)
        content = page.locator("#chat-message-input").input_value()
        assert content.startswith("Сравни") and content.count("согласованный фрагмент") == 1 and "X" not in content
        assert not posts
        browser.close()
