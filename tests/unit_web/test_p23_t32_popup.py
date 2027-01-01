"""Exercise the Settings OAuth handoff in Chromium without a live provider."""

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, environment

__source_only__ = True

APP = "https://fixture.test"
SETTINGS = APP + "/web/settings?tab=connections"
RETURN = SETTINGS + "#conn-ws-yandex_mail"
START = "/web/settings/mail-connections/yandex_mail/oauth/start"
CALLBACK = "/web/settings/mail-connections/yandex_mail/oauth/callback"
PROVIDER = "https://provider.test/authorize"
SCRIPTS = ("shell.js", "source-connect.js", "settings.js")
CONSENT = "Войти через Яндекс ID"
VERIFIED = "fixture-mailbox@example.test"
ERROR = "Тестовый провайдер отклонил запрос."


@pytest.fixture
def connector_browser():
    dialog = (
        environment()
        .from_string('{% from "web/_icons.html" import icon %}{% include "web/_source_connect_dialog.html" %}')
        .render()
    )
    scripts = "".join(f'<script defer src="/static/js/{script}"></script>' for script in SCRIPTS)
    fixture = SimpleNamespace(
        hold=False, held=[], fragments=[], posts=[], returns=0, verified=False, reject=False, error=False
    )

    def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if request.url == PROVIDER:
            return route.fulfill(
                content_type="text/html; charset=utf-8", body=f'<a href="{APP}{CALLBACK}">Ответить провайдеру</a>'
            )
        if url.netloc != "fixture.test":
            return route.abort()
        if url.path.startswith("/static/js/") and url.path.rsplit("/", 1)[-1] in SCRIPTS:
            return route.fulfill(path=ROOT / "app" / url.path.lstrip("/"), content_type="application/javascript")
        if url.path == START:
            fixture.posts.append((request.method, request.is_navigation_request(), parse_qs(request.post_data or "")))
            return route.fulfill(content_type="text/html", body=f'<script>location.replace("{PROVIDER}")</script>')
        if url.path == CALLBACK:
            fixture.verified = not fixture.reject
            fixture.error = fixture.reject
            fixture.returns += 1
            return route.fulfill(content_type="text/html", body=f'<script>location.replace("{RETURN}")</script>')
        if url.path != "/web/settings":
            return route.abort()
        if request.headers.get("x-source-connect"):
            fixture.fragments.append(request.headers)
            if fixture.hold:
                fixture.held.append(route)
                return
            return route.fulfill(content_type="text/html", body=fragment(fixture.verified))
        notice = f'<p role="alert">{ERROR}</p>' if fixture.error else ""
        return route.fulfill(
            content_type="text/html",
            body=f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">{scripts}</head><body>
                <main id="page-content" data-settings-tab="connections">
                    <div data-connectors data-connector-user="101" data-connector-workspace="7">
                        <template data-settings-connector-return>{notice}</template>
                        <div data-p12-connectors="workspace-connectors">
                            <section id="conn-ws-yandex_mail" class="settings-connector-card"
                                     data-connector-platform="yandex_mail" data-connector-category="mail">
                                <button data-dialog-open="source-connect-dialog" data-source-connect="yandex_mail">
                                    <span class="settings-connector-title">Яндекс Почта</span>
                                </button>
                            </section>
                        </div>
                    </div>
                </main>{dialog}</body></html>""",
        )

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None)
        context = browser.new_context(service_workers="block")
        context.route("**/*", serve)
        fixture.page = context.new_page()
        fixture.page.goto(SETTINGS)
        fixture.dialog = fixture.page.locator("#source-connect-dialog")
        fixture.progress = fixture.dialog.locator("[data-connect-progress]")
        fixture.launcher = fixture.page.locator('[data-source-connect="yandex_mail"]')
        fixture.consent = fixture.dialog.get_by_role("button", name=CONSENT)
        yield fixture
        context.close()
        browser.close()


def fragment(verified):
    if verified:
        return f"""<section data-connector-platform="yandex_mail" data-service-state="connected">
            <p class="source-connect-success">{VERIFIED}</p>
        </section>"""
    return f"""<section data-connector-platform="yandex_mail" data-service-state="add">
        <form method="post" action="{START}" data-connect-navigate>
            <input type="hidden" name="_csrf" value="fixture-csrf">
            <button type="submit">{CONSENT}</button>
        </form>
    </section>"""


def assert_post(fixture):
    assert fixture.posts == [("POST", True, {"_csrf": ["fixture-csrf"]})]


def open_provider(fixture):
    fixture.launcher.click()
    with fixture.page.context.expect_page() as popup_event:
        fixture.consent.click()
    popup = popup_event.value
    popup.wait_for_url(PROVIDER)
    assert popup.evaluate("window.opener === null")
    expect(fixture.progress).to_be_visible()
    assert fixture.page.url == SETTINGS
    assert_post(fixture)
    return popup


@pytest.mark.parametrize("slow", [False, True], ids=["fast", "slow"])
def test_settings_get_progress_is_delayed(connector_browser, slow):
    fixture = connector_browser
    fixture.hold = True
    now = datetime.now(timezone.utc)
    fixture.page.clock.install(time=now)
    fixture.page.clock.pause_at(now + timedelta(seconds=10))
    with fixture.page.expect_request(lambda request: request.headers.get("x-source-connect") == "yandex_mail"):
        fixture.launcher.evaluate("button => button.click()")
    fixture.page.clock.run_for(299)
    assert fixture.progress.is_hidden()
    if slow:
        fixture.page.clock.run_for(1)
        assert fixture.progress.is_visible()
    assert len(fixture.held) == 1
    fixture.held[0].fulfill(content_type="text/html", body=fragment(False))
    expect(fixture.consent).to_be_visible()
    fixture.page.clock.run_for(300)
    assert fixture.progress.is_hidden()


@pytest.mark.parametrize("reject", [False, True], ids=["confirmed", "error"])
def test_settings_provider_return_reloads_original_dialog(connector_browser, reject):
    fixture = connector_browser
    fixture.reject = reject
    popup = open_provider(fixture)
    with popup.expect_event("close"):
        popup.get_by_role("link", name="Ответить провайдеру").click()
    if reject:
        expect(fixture.dialog.get_by_role("alert")).to_have_text(ERROR)
        expect(fixture.consent).to_be_visible()
        expect(fixture.dialog.get_by_text(VERIFIED)).to_have_count(0)
    else:
        expect(fixture.dialog.get_by_text(VERIFIED)).to_be_visible()
    expect(fixture.progress).to_be_hidden()
    assert fixture.page.url == SETTINGS
    assert len(fixture.fragments) == 2
    for headers in fixture.fragments:
        assert (headers["x-app-user"], headers["x-app-workspace"]) == ("101", "7")
    assert fixture.returns == 1
    assert_post(fixture)


def test_settings_provider_cancel_restores_retry(connector_browser):
    fixture = connector_browser
    popup = open_provider(fixture)
    popup.close()
    fixture.page.bring_to_front()
    expect(fixture.consent).to_be_visible()
    expect(fixture.progress).to_be_hidden()
    expect(fixture.dialog.get_by_text(VERIFIED)).to_have_count(0)
    assert fixture.page.url == SETTINGS
    assert fixture.returns == 0
    assert_post(fixture)


def test_blocked_settings_popup_uses_native_form_navigation(connector_browser):
    fixture = connector_browser
    fixture.page.evaluate("window.open = () => null")
    fixture.launcher.click()
    fixture.consent.click()
    fixture.page.wait_for_url(PROVIDER)
    fixture.page.get_by_role("link", name="Ответить провайдеру").click()
    fixture.page.wait_for_url(RETURN)
    expect(fixture.dialog.get_by_text(VERIFIED)).to_be_visible()
    assert fixture.page.context.pages == [fixture.page]
    assert fixture.returns == 1
    assert_post(fixture)


@pytest.mark.parametrize("x,y,w,h", [(180, 60, 1300, 900), (-1400, 90, 1100, 820), (0, 0, 480, 620)])
def test_oauth_popup_position(connector_browser, x, y, w, h):
    fixture = connector_browser
    fixture.page.evaluate(
        """([screenX,screenY,outerWidth,outerHeight]) => {
            for (const [key,value] of Object.entries({screenX,screenY,outerWidth,outerHeight})) {
                Object.defineProperty(window,key,{value,configurable:true});
            }
            const open = window.open;
            window.open = (...args) => {window.requested = args[2]; return open.apply(window,args);};
        }""",
        [x, y, w, h],
    )
    popup = open_provider(fixture)
    try:
        features = dict(s.split("=") for s in fixture.page.evaluate("window.requested").split(",") if "=" in s)
        assert int(features["left"]) == x + (w - min(w, 560)) // 2
        assert int(features["top"]) == y + (h - min(h, 750)) // 2
        assert (int(features["width"]), int(features["height"])) == (min(w, 560), min(h, 750))
    finally:
        popup.close()


@pytest.mark.parametrize("sources", [True, False])
def test_calendar_callback_returns_to_same_dialog_for_empty_list(connector_browser, sources):
    fixture = connector_browser
    page = fixture.page
    env = environment()
    platform = "yandex_calendar"
    path = "/web/sources" if sources else "/web/settings"
    parent = APP + path
    target = parent + ("#connect-" if sources else "#conn-ws-") + platform
    start = "/web/settings/calendar-connections/yandex/oauth/start"
    actor = SimpleNamespace(state=SimpleNamespace(web_user=SimpleNamespace(id=101), tenant_id=7))
    dialog = env.from_string(
        '{% from "web/_icons.html" import icon %}{% include "web/_source_connect_dialog.html" %}'
    ).render(request=actor)
    pending = False
    seen = []

    def serve(route):
        nonlocal pending
        req = route.request
        url = urlsplit(req.url)
        if url.path == "/static/js/web-session.js":
            return route.fulfill(path=ROOT / "app/static/js/web-session.js", content_type="application/javascript")
        if url.path == start:
            assert req.method == "POST"
            return route.fulfill(content_type="text/html", body=f'<script>location.replace("{PROVIDER}")</script>')
        if url.path == CALLBACK:
            pending = True
            return route.fulfill(content_type="text/html", body=f'<script>location.replace("{target}")</script>')
        if req.headers.get("x-source-connect") == platform:
            seen.append(pending)
            if pending:
                markup = env.get_template("web/_yandex_calendar_picker.html").render(
                    labels=[], creating=False, handle="opaque", csrf="fixture", settings_dialog=not sources
                )
            else:
                attrs = 'data-connect-external target="_blank"' if sources else "data-connect-navigate"
                markup = f'<form method="post" action="{start}" {attrs}><button>Подключить</button></form>'
            return route.fulfill(
                content_type="text/html",
                body=f'<section data-connector-platform="{platform}" data-service-state="add">{markup}</section>',
            )
        if url.path != path:
            return route.fallback()
        scripts = "".join(f'<script defer src="/static/js/{script}"></script>' for script in SCRIPTS)
        return route.fulfill(
            content_type="text/html",
            body=f"""<!doctype html><html><head><meta charset="utf-8">
          <script src="/static/js/web-session.js"></script>{scripts}</head><body>
          <main id="page-content"><div data-connectors data-connector-user="101" data-connector-workspace="7">
          <section id="conn-ws-yandex_calendar" class="settings-connector-card">
          <button data-dialog-open="source-connect-dialog" data-source-connect="{platform}">Календарь</button>
          </section></div></main>{dialog}</body></html>""",
        )

    page.context.route("**/*", serve)
    page.goto(parent)
    page.get_by_role("button", name="Календарь").click()
    with page.context.expect_page() as popup_event:
        fixture.dialog.get_by_role("button", name="Подключить").click()
    popup = popup_event.value
    popup.wait_for_url(PROVIDER)
    with popup.expect_event("close", timeout=6000):
        popup.get_by_role("link", name="Ответить провайдеру").click()
    expect(fixture.dialog.get_by_role("button", name="Создать календарь")).to_be_visible()
    assert seen == [False, True] and page.url == parent
