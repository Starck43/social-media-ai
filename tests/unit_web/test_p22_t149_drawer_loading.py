"""Controlled embedded responses exercise the real shared task drawer."""

from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "width,height,motion", [(1440, 900, "no-preference"), (390, 844, "reduce"), (844, 390, "reduce")]
)
def test_drawer_centers_loader_hides_it_on_load_and_reopens(width, height, motion):
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    drawer = env.get_template("web/_task_editor_dialog.html").render()
    styles = "\n".join(
        (ROOT / "app/static/css" / file).read_text() for file in ("theme.css", "ui.css", "task-editor.css")
    )
    script = (ROOT / "app/static/js/task-editor-dialog.js").read_text()
    html = (
        f'<!doctype html><html lang="ru"><head><meta charset="utf-8"><style>{styles}</style></head><body>'
        '<a id="first" href="/web/tasks/12" data-unified-task-editor>Open task</a>'
        '<a id="second" href="/web/tasks/13" data-unified-task-editor>Other task</a>'
        f"{drawer}<script>{script}</script></body></html>"
    )
    waiting = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page(
            viewport={"width": width, "height": height},
            color_scheme="dark" if width < 768 else "light",
            reduced_motion=motion,
        )

        def respond(route):
            if "embedded=1" in route.request.url:
                waiting.append(route)
            else:
                route.fulfill(content_type="text/html", body=html)

        page.route("http://fixtures.test/**", respond)
        page.goto("http://fixtures.test/web/tasks")
        first = page.locator("#first")
        second = page.locator("#second")
        dialog = page.locator("[data-unified-editor-dialog]")
        loader = dialog.locator("[data-dialog-loader]")
        skeleton = loader.locator(".task-editor-dialog-skeleton")
        frame = dialog.locator("iframe")
        with page.expect_request("**/12?embedded=1"):
            first.click()
        expect(dialog).to_have_class("task-editor-dialog is-open")
        expect(skeleton).to_be_visible()
        expect(frame).to_have_attribute("aria-busy", "true")
        dialog.evaluate("el => Promise.all(el.getAnimations().map(a => a.finished))")
        dx, dy = loader.evaluate(
            """el => {
                const body = el.getBoundingClientRect();
                const group = el.firstElementChild.getBoundingClientRect();
                return [Math.abs(body.x + body.width / 2 - group.x - group.width / 2),
                        Math.abs(body.y + body.height / 2 - group.y - group.height / 2)];
            }"""
        )
        assert dx < 2 and dy < 2
        assert waiting
        waiting.pop(0).fulfill(content_type="text/html", body="<main id='page-content'>Task form</main>")
        expect(loader).to_be_hidden()
        expect(frame).to_have_attribute("aria-busy", "false")
        expect(page.frame_locator("[data-unified-editor-dialog] iframe").get_by_text("Task form")).to_be_visible()
        page.keyboard.press("Escape")
        expect(dialog).not_to_have_attribute("open", "")
        expect(first).to_be_focused()

        with page.expect_request("**/12?embedded=1"):
            first.click()
        expect(loader).to_be_visible()
        close = page.get_by_role("button", name="Закрыть редактор")
        expect(close).to_be_visible()
        close.click()
        expect(dialog).not_to_have_attribute("open", "")
        expect(first).to_be_focused()
        with page.expect_request("**/13?embedded=1"):
            second.click()
        expect(loader).to_be_visible()
        assert waiting[-1].request.url.endswith("/13?embedded=1")
        waiting[-1].fulfill(status=503, content_type="text/html", body="<p>Temporary unavailable</p>")
        expect(loader).to_be_hidden()
        expect(
            page.frame_locator("[data-unified-editor-dialog] iframe").get_by_text("Temporary unavailable")
        ).to_be_visible()
        page.get_by_role("button", name="Закрыть редактор").click()
        expect(dialog).not_to_have_attribute("open", "")
        expect(second).to_be_focused()
        browser.close()
