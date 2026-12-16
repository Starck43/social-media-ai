"""Account confirmation with the actual shared shell, no external traffic."""

from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, context, environment

__source_only__ = True


@pytest.mark.parametrize("width,theme", [(390, "dark"), (1440, "light")])
def test_email_required_in_shared_confirmation(width, theme):
    ctx = context("account")
    html = environment().get_template("web/settings.html").render(**ctx)
    posts = []

    def respond(route):
        path = urlsplit(route.request.url).path
        if path.startswith("/static/") and (ROOT / "app" / path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / path[1:])
        if path == "/web/settings/account/delete":
            posts.append(parse_qs(route.request.post_data))
            return route.fulfill(content_type="text/html", body="<p>Signed out</p>")
        if path == "/web/settings":
            return route.fulfill(content_type="text/html", body=html)
        route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 830})
        page.set_default_timeout(2500)
        page.route("**/*", respond)
        page.goto("http://fixture.test/web/settings?tab=account")
        page.evaluate("mode => window.AppTheme.setMode(mode)", theme)
        trigger = page.locator("[data-confirm-email] button")
        trigger.press("Enter")
        email = page.locator("#ui-confirm input")
        expect(email).to_be_focused()
        accept = page.locator("[data-confirm-accept]")
        email.fill("wrong@example.org")
        expect(accept).to_be_disabled()
        email.fill(ctx["user"].email)
        expect(accept).to_be_enabled()
        page.keyboard.press("Escape")
        assert not posts
        trigger.click()
        expect(email).to_have_value("")
        expect(accept).to_be_disabled()
        email.fill(ctx["user"].email)
        with page.expect_response("**/account/delete"):
            accept.click(no_wait_after=True)
        assert posts == [{"confirmation": [ctx["user"].email], "_csrf": [ctx["csrf"]]}]
        browser.close()
