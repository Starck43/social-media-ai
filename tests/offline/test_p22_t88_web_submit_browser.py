"""Exercise native editor navigation using delayed, fully intercepted browser responses."""

import time
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from jinja2 import Environment, FileSystemLoader

__source_only__ = True
sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
ROOT = Path(__file__).resolve().parents[2]


def _editor():
    env = Environment(
        loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True, extensions=["jinja2.ext.do"]
    )
    env.filters["ui_label"] = str
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    steps = env.get_template("web/_task_editor_automation.html").render(
        values={"task_type": "web", "web_mode": "urls"},
        task_type="web",
        human_fields=True,
        selected_sources=[],
        timezone_name="Europe/Moscow",
        automation={"platforms": {}, "sources": [], "scenarios": [], "can_digest": False},
    )
    scripts = "".join(
        "<script>" + (ROOT / "app/static/js" / name).read_text() + "</script>"
        for name in ("task-editor.js", "task-editor-dialog.js")
    )
    return (
        '<meta charset="utf-8"><form method="post" action="/new" data-task-editor data-track-dirty '
        'data-initial-step="schedule"><input name="_csrf" value="fixture"><input name="title">'
        "<div data-task-step-controls></div><div data-task-summary></div>"
        + steps
        + '<button type="submit" name="intent" value="save" data-task-save hidden>Save</button></form>'
        + scripts
    )


def test_native_web_publish_pending_error_and_success():
    html = _editor()
    posts, errors = [], []

    def respond(route):
        req = route.request
        if req.url == "https://editor.test/new":
            if req.method == "POST":
                data = parse_qs(req.post_data or "", keep_blank_values=True)
                posts.append(data)
                time.sleep(0.9)  # Probe inside the pending document, not after navigation.
                if data.get("web_urls", [""])[0]:
                    return route.fulfill(status=303, headers={"location": "/saved"})
                return route.fulfill(status=422, content_type="text/html", body=html + '<p role="alert">Retry</p>')
            return route.fulfill(content_type="text/html", body=html)
        if req.url == "https://editor.test/saved":
            return route.fulfill(content_type="text/html", body="<h1>Saved</h1>")
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.set_default_timeout(6000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", respond)
        page.goto("https://editor.test/new")
        save = page.locator('[data-task-step="schedule"] button[name="intent"]')
        # A later form handler can veto navigation; never leave its button locked.
        save.evaluate("b => b.form.addEventListener('submit', e => e.preventDefault(), {once:true})")
        save.click()
        assert save.is_enabled() and not posts
        for expected_status in (422, 303):
            page.locator('input[name="title"]').fill("Web")
            if expected_status == 303:
                page.locator('[name="web_urls"]').evaluate(
                    "el => { el.value = 'https://public.example/doc'; el.dispatchEvent(new Event('input',{bubbles:true})); }"
                )
            save.evaluate(
                """button => {
                const form = button.form;
                const duplicate = () => !form.dispatchEvent(new SubmitEvent('submit',
                    {bubbles:true,cancelable:true,submitter:button}));
                form.addEventListener('submit', () => {
                    const immediate = duplicate();
                    setTimeout(() => {
                        const observed = [immediate, button.disabled, button.getAttribute('aria-busy'), duplicate()];
                        sessionStorage.setItem('pending',JSON.stringify(observed));
                        if (button.disabled) form.requestSubmit(button);
                    },350);
                }, {once:true});
            }"""
            )
            with page.expect_response(lambda r: r.request.method == "POST") as response:
                save.press("Enter")
            assert response.value.status == expected_status
            if expected_status == 422:
                page.get_by_text("Retry", exact=True).wait_for()
                assert save.is_enabled() and save.get_attribute("aria-busy") is None
            else:
                page.get_by_text("Saved", exact=True).wait_for()
            assert page.evaluate("JSON.parse(sessionStorage.getItem('pending'))") == [True, True, "true", True]
            page.evaluate("sessionStorage.removeItem('pending')")
        assert len(posts) == 2 and not errors
        for fields in posts:
            assert fields["intent"] == ["publish"] and fields["task_type"] == ["web"]
            assert fields["_csrf"] == ["fixture"]
        assert posts[0]["web_urls"] == [""] and posts[1]["web_urls"] == ["https://public.example/doc"]
        browser.close()
