"""Run the real widget controller, templates and provider frames with offline SDK doubles."""

import os
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, environment

__source_only__ = True

GOOGLE = """
window.google = {accounts:{id:{
    initialize(opts) {this.settings = opts;},
    renderButton(container, opts) {
        if(this.settings.nonce !== 'bound' || this.settings.auto_select !== false) throw Error();
        container.append(document.createElement('iframe'));
        window.approve = () => this.settings.callback({credential:'synthetic.jwt.signature'});
    }
}}};
"""
YANDEX = """
window.YaAuthSuggest = {async init(params, origin, options) {
    if(params.response_type !== 'code' || !params.code_challenge || origin !== 'http://fixture.test') throw Error();
    const root = document.getElementById(options.parentId);
    const frame = document.createElement('iframe');
    frame.style.display = 'none';
    root.append(frame);
    const button = document.createElement('button');
    button.textContent = 'Войти с Яндекс ID';
    root.append(button);
    return {handler: () => new Promise(() => {})};
}};
"""


@pytest.mark.parametrize("mode", ["login", "register", "link", "reauth"])
def test_widget_fallback_and_completion(mode):
    env = environment()
    providers = [dict(id=p, label=p, linked=False, configured=True) for p in ("google", "yandex")]
    template = {"link": "_account_social_signin", "reauth": "social_reauth"}.get(mode, mode)
    content = env.get_template(f"web/{template}.html").render(
        social_widget_origin="http://sdk.test",
        csrf="bound-csrf",
        account_csrf="bound-csrf",
        flashes=[],
        google_auth_configured=True,
        yandex_auth_configured=True,
        providers=providers[:1],
        target=providers[1],
        user={"username": "owner"},
        challenge="bound-challenge",
        social_signin_profiles=providers,
    )
    complete = env.get_template("web/social_widget_complete.html").render(target="/web/", state="yandex-test")
    posted = []
    blocked = False

    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname == "sdk.test":
            if url.path == "/web/auth/widget-frame":
                frame = env.get_template("web/social_widget_frame.html").render(
                    app_origin="http://fixture.test", widget_origin="http://sdk.test"
                )
                return route.fulfill(content_type="text/html", body=frame)
            if url.path == "/static/js/social-provider.js":
                return route.fulfill(path=ROOT / "app/static/js/social-provider.js")
            return route.abort()
        if url.hostname != "fixture.test":
            if not blocked and url.hostname in ("accounts.google.com", "yastatic.net"):
                return route.fulfill(
                    content_type="text/javascript", body=GOOGLE if "google" in url.hostname else YANDEX
                )
            return route.abort()
        if url.path.startswith("/static/") and (path := ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=path)
        if url.path.endswith("/widget"):
            provider = url.path.split("/")[-2]
            assert req.method == "POST" and "bound-csrf" in req.post_data and mode in req.post_data
            if mode == "reauth":
                assert "bound-challenge" in req.post_data
            return route.fulfill(
                json=dict(
                    provider_id=provider,
                    state=provider + "-test",
                    nonce="bound",
                    client_id="client",
                    params={"response_type": "code", "code_challenge": "challenge"},
                )
            )
        if req.method == "POST":
            posted.append((url.path, parse_qs(req.post_data)))
        return route.fulfill(
            content_type="text/html", body={"/entry": content, "/complete": complete}.get(url.path, "")
        )

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None)
        context = browser.new_context(viewport={"width": 375, "height": 812}, color_scheme="dark")
        page = context.new_page()
        page.context.route("**/*", intercept)
        entry = "http://fixture.test/entry"
        page.goto(entry)
        forms = page.locator("[data-social-widget]")
        expect(forms).to_have_count(2 if mode == "link" else 1)
        if mode in ("login", "register"):
            expect(page.locator('[data-social-widget="google"]')).to_have_count(0)
        expect(forms.first.locator("iframe")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        frame = forms.first.locator("iframe").element_handle().content_frame()
        assert frame.evaluate("""() => {
            try { return parent.document.querySelector('input[name="_csrf"]').value; }
            catch (error) { return error.name; }
        }""") == "SecurityError"
        page.evaluate(
            """() => window.postMessage({type:'google-credential', credential:'untrusted'}, location.origin)"""
        )
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(resolve))")
        assert not posted
        if mode == "link":
            expect(forms.first.locator("button")).to_be_visible()
        else:
            expect(forms.first.locator("button")).to_be_hidden()
            page.get_by_text("Открыть вход на сайте сервиса").click()
            expect(forms.first.locator("button")).to_be_visible()
            page.reload()
        expect(forms.first.locator("iframe")).to_be_visible()
        if mode in ("login", "register"):
            expect(forms.last.locator("iframe")).to_be_visible()
            popup = page.context.new_page()
            popup.goto("http://fixture.test/complete")
            page.wait_for_url("**/web/")
        else:
            google = forms.first.locator("iframe").element_handle().content_frame()
            google.evaluate("window.approve()")
            page.wait_for_url("**/google/credential")
            assert posted == [
                (
                    "/web/auth/oauth/google/credential",
                    {"state": ["google-test"], "_csrf": ["bound-csrf"], "credential": ["synthetic.jwt.signature"]},
                )
            ]
        blocked = True
        page.set_viewport_size({"width": 1280, "height": 850})
        page.emulate_media(color_scheme="light")
        page.goto(entry)
        expect(forms.first.locator("button")).to_be_visible()
        forms.first.locator("button").press("Enter")
        page.wait_for_url("**/reauth" if mode == "reauth" else "**/start")
        assert posted[-1][1]["_csrf"] == ["bound-csrf"]
        browser.close()
