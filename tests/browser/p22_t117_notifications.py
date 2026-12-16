"""Offline Chromium check. Supply a scratch directory containing vendor/{tailwind,htmx,alpine}.js."""

import runpy
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

root = Path(sys.argv[1])
sys.argv = ["tests/shell_page_fixtures.py", "--out", str(root / "pages")]
fixtures = runpy.run_path(sys.argv[0])
ctx = dict(
    fixtures["common"],
    section="settings",
    tab="notifications",
    visible_tabs=["account", "notifications", "connections"],
)
html = fixtures["offline"](fixtures["env"].get_template("web/settings.html").render(**ctx))
(root / "account.html").write_text(html)

base = "http://fixture.test/web/settings?tab=notifications"
defaults = dict(version=1, connections=True, tasks=True, popup=False, quiet=False, start="22:00", end="08:00")


def item(i, kind, category="results"):
    return dict(
        key=f"notification:user:101:{i}",
        kind=kind,
        id=i,
        read_id=i,
        user_id=101,
        workspace_id=7,
        category=category,
        title="Собрать сводку",
        message="Проверьте доступ к источнику" if category == "errors" else "Готово",
        severity="action_required" if category == "errors" else "info",
        scope="personal",
        destination=f"/notifications/open/{i}",
        action="read",
        created_at="2026-12-16T13:00:00Z",
    )


tg = dict(
    key="connection:7:101:telegram:reauth",
    kind="connection",
    platform="telegram",
    state="reauth",
    workspace_id=7,
    scope="personal",
    read_id=None,
    title="Telegram",
    message="Обновите доступ",
    created_at="",
    destination="/settings?tab=connections",
    action="open",
)


def run(browser, width, theme):
    page = browser.new_page(viewport=dict(width=width, height=800), color_scheme=theme)
    page.set_default_timeout(3500)
    page.add_init_script(f"localStorage.setItem('theme','{theme}')")
    events = []
    errors = []
    calls = []
    prefs = dict(defaults)
    read = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    def respond(route):
        url = urlsplit(route.request.url)
        path = url.path
        if url.hostname != "fixture.test":
            return route.abort()
        if path.startswith("/static/"):
            source = (
                root / "vendor" / path.split("/")[-1] if path.startswith("/static/vendor/") else Path("app") / path[1:]
            )
            return route.fulfill(path=source) if source.is_file() else route.abort()
        if path == "/web/settings" and route.request.headers.get("x-source-connect") == "telegram":
            return route.fulfill(
                content_type="text/html",
                body='<section data-connector-platform="telegram" data-service-state="renew"><button>Войти в Telegram</button></section>',
            )
        if path == "/web/settings":
            return route.fulfill(path=root / "account.html")
        if path == "/web/notifications/preferences":
            calls.append(route.request.method)
            if route.request.method == "POST":
                data = route.request.post_data_json
                assert data["_csrf"] == "local-fixture-only"
                prefs.update(data["preferences"])
                prefs.pop("connections", None)
            return route.fulfill(json=dict(user_id=101, preferences=prefs))
        context = dict(user_id=101, workspace_id=7)
        if path == "/web/notifications/read-all":
            read.extend(parse_qs(route.request.post_data)["ids"])
            events[:] = [e for e in events if str(e.get("id")) not in read]
            return route.fulfill(json=dict(context=context, marked=len(read)))
        if path == "/web/notifications":
            return route.fulfill(
                json=dict(
                    context=context,
                    count=len(events),
                    notifications=events,
                    has_more=False,
                    complete=True,
                    task_events_authorized=False,
                )
            )
        return route.abort()

    page.route("**/*", respond)
    page.goto(base)
    bell = page.locator(".shell-bell")
    panel = page.locator(".ui-notification-panel")
    editor = page.locator("[data-notification-editor]")
    expect(editor.locator("tbody tr")).to_have_count(8)
    expect(editor.locator("fieldset")).to_be_enabled()
    editor.screenshot(path=str(root / f"editor-{width}-{theme}.png"))
    assert calls == ["GET"], calls
    expect(editor.get_by_text("Импортировать из браузера")).to_be_hidden()
    bell.press("Enter")
    expect(panel.get_by_text("Здесь пока нет уведомлений")).to_be_visible()
    page.keyboard.press("Escape")
    expect(bell).to_be_focused()
    editor.get_by_role("switch", name="Всплывающие уведомления", exact=True).press("Space")
    editor.get_by_role("switch", name="Дайджесты и сводки в центре").press("Space")
    editor.get_by_role("button", name="Сохранить", exact=True).click()
    expect(editor.get_by_text("Настройки сохранены для вашего аккаунта.")).to_be_visible()
    assert prefs["popup"] and prefs["categories"]["digests"] == "off", prefs
    events.extend([item(1, "notification"), item(2, "notification", "errors"), tg])
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator(".shell-attention-popup")).to_be_visible()
    page.locator(".shell-attention-popup button").first.click()
    expect(panel.locator("article")).to_have_count(3)
    for surface in (panel, page.locator(".shell-attention-popup")):
        assert surface.evaluate("el => getComputedStyle(el).backgroundColor !== 'rgba(0, 0, 0, 0)'")
    panel.screenshot(path=str(root / f"bell-{width}-{theme}.png"))
    panel.get_by_text("Требуют внимания", exact=True).click()
    expect(panel.locator("article")).to_have_count(2)
    panel.get_by_text("Обновить доступ", exact=True).click()
    expect(page.get_by_text("Войти в Telegram")).to_be_visible()
    page.keyboard.press("Escape")
    expect(panel).to_be_visible()
    panel.get_by_text("Прочитать показанные", exact=True).click()
    expect(panel.locator("article")).to_have_count(1)
    assert read == ["2"], read
    panel.get_by_text("Непрочитанные", exact=True).click()
    expect(panel.locator("article")).to_have_count(1)
    assert page.evaluate(
        'document.documentElement.scrollWidth<=innerWidth && [...document.querySelectorAll(".ui-notification-panel,.notification-choices,.ui-notification-list")].every(n=>n.scrollWidth<=n.clientWidth+1)'
    )
    panel.get_by_label("Настройки уведомлений").click()
    expect(panel).to_be_hidden()
    assert page.url.endswith("#account-notifications")
    editor.get_by_role("switch", name="Тихие часы").press("Space")
    editor.locator("input[type=time]").first.fill("08:00")
    editor.get_by_role("button", name="Сохранить", exact=True).click()
    expect(editor.get_by_text("Проверьте значения настроек и времени.")).to_be_visible()
    assert calls.count("POST") == 1
    assert not errors, errors
    print(width, theme, "PASS", flush=True)
    page.close()


with sync_playwright() as runtime:
    browser = runtime.chromium.launch()
    for width in (390, 1440):
        for theme in ("light", "dark"):
            run(browser, width, theme)
    browser.close()
