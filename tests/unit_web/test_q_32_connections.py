"""Settings and chat handoff, using local assets and no real credentials."""

from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, context, environment

__source_only__ = True


@pytest.mark.parametrize("engine,width,theme", [("chromium", 360, "dark"), ("webkit", 1280, "light")])
def test_connection_actions(engine, width, theme):
    ctx = context("connections")
    ctx["perms"].can_open_chat = True
    ctx["perms"].can = lambda *args: True
    ctx.update(google_calendar_oauth_configured=True, calendar_can_create=True)
    vk = ctx["connections"][0]
    ctx["connections"] += [
        dict(vk, platform="telegram", title="Telegram", is_oauth=False, manual_kinds=[]),
        dict(vk, platform="google_calendar", title="Google", is_oauth=False, manual_kinds=[], status=None),
        dict(vk, platform="slack", title="Slack", plan_allowed=False, manual_kinds=[], status=None),
    ]
    env = environment()
    html = env.get_template("web/settings.html").render(**ctx)
    ctx.update(
        request=SimpleNamespace(headers={"X-Source-Connect": "telegram"}),
        service_state="add",
        attempt=None,
        recovery_target=None,
        recovery_revision=None,
        login_error=None,
        request_key="fixture",
        login_tokens=dict(attach="csrf", start="start"),
        reusable=[dict(subject_key="737", authorization_id=4, revision=3)],
    )
    fragment = env.get_template("web/telegram_login.html").render(**ctx)
    ctx.update(service_state="connected", can_attach=False, reusable=[])
    success = env.get_template("web/telegram_login.html").render(**ctx)
    posts = []

    def respond(route):
        path = urlsplit(route.request.url).path
        if path.startswith("/static/") and (ROOT / "app" / path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / path[1:])
        if route.request.method == "POST":
            posts.append((path, parse_qs(route.request.post_data)))
        if route.request.headers.get("x-source-connect") == "telegram":
            return route.fulfill(content_type="text/html", body=success if posts else fragment)
        if path == "/web/settings":
            return route.fulfill(content_type="text/html", body=html)
        route.abort()

    with sync_playwright() as runtime:
        browser = getattr(runtime, engine).launch()
        page = browser.new_page(viewport={"width": width, "height": 850})
        page.set_default_timeout(3500)
        page.route("**/*", respond)
        page.goto("http://fixture.test/web/settings?tab=connections#conn-ws-google_calendar")
        page.evaluate("mode => window.AppTheme.setMode(mode)", theme)
        google = page.locator("#conn-ws-google_calendar")
        expect(google.locator(".settings-connector-body")).to_be_visible()
        assert google.locator("form").evaluate("f=>new FormData(f).get('access_mode')") == "read_only"
        page.locator("#chat-dock-toggle").press("Enter")
        options = page.locator("[data-connection-options]")
        expect(options).to_be_visible()
        assert "Slack" not in options.inner_text()
        options.get_by_text("Telegram").click()
        form = page.locator("#source-connect-dialog form[action$='/attach']")
        expect(form).to_be_visible()
        assert form.evaluate("f=>f.scrollWidth <= f.clientWidth+1")
        form.locator("button").click()
        assert not posts
        form.locator("input[type=checkbox]").check()
        with page.expect_response("**/attach"):
            form.locator("button").click()
        assert posts == [
            (
                "/web/settings/telegram-accounts/workspace/accounts/4/attach",
                dict(_csrf=["csrf"], expected_revision=["3"], confirm=["attach-workspace"]),
            )
        ]
        expect(page.locator(".source-connect-success svg")).to_be_visible()
        expect(page.locator("#conn-ws-telegram .settings-connector-badge-wrap")).to_contain_text("Доступ разрешён")
        browser.close()
