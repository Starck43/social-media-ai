"""DB-free browser checks for the standalone reader and shared status chips."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.web.deps import templates

__source_only__ = True  # Local template fixtures and intercepted assets only.

STATIC = Path(__file__).resolve().parents[2] / "app" / "static"


@pytest.fixture(scope="module")
def chromium():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or None)
        try:
            yield browser
        finally:
            browser.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize(("width", "radius"), [(1440, "16px"), (390, "12px")])
def test_standalone_file_reader_geometry(chromium, theme, width, radius):
    html = templates.env.get_template("web/file_workspace.html").render(
        file={"id": 1, "name": "example.txt"},
        connection_id=1,
        action_url="/web/workspace?fixture=1",
        file_csrf="fixture",
        consent={"processing": False, "retention": False},
        results_enabled=False,
        preview=None,
    )
    page = chromium.new_page(viewport={"width": width, "height": 850}, color_scheme=theme)
    try:

        def serve(route):
            if route.request.url == "http://fixture.test/reader":
                route.fulfill(content_type="text/html; charset=utf-8", body=html)
            elif route.request.url.split("?")[0] == "http://fixture.test/static/css/file_workspace.css":
                route.fulfill(content_type="text/css", path=STATIC / "css/file_workspace.css")
            else:
                route.abort()

        page.route("**/*", serve)
        page.goto("http://fixture.test/reader")
        for selector, expected in ((".card", radius), ("button", "8px"), ("select", "8px"), (".status", "8px")):
            values = page.locator(selector).evaluate_all("els => els.map(e => getComputedStyle(e).borderRadius)")
            assert values and set(values) == {expected}
    finally:
        page.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_mobile_chip_wraps_without_clipping(chromium, theme):
    macro = templates.env.get_template("web/_ui_components.html").module.status_chip
    long_text = "Невозможно проверить подключение: " + "продление" * 12
    page = chromium.new_page(viewport={"width": 390, "height": 844}, color_scheme=theme)
    try:
        page.set_content(
            f'<!doctype html><html class="{theme}"><main class="ui-shell"><section class="ui-card">'
            f'{macro("O-5", icon_name="info")}{macro(long_text, icon_name="info")}</section></main></html>'
        )
        for layer in ("theme", "ui", "shell"):
            page.add_style_tag(path=STATIC / f"css/{layer}.css")
        chips = page.locator(".ui-status-chip")
        assert chips.count() == 2
        labels = chips.locator(":scope > span")
        assert labels.nth(1).text_content() == long_text
        assert labels.nth(0).evaluate("e => e.offsetHeight <= Math.ceil(parseFloat(getComputedStyle(e).lineHeight))")
        assert labels.nth(1).evaluate("e => e.offsetHeight > 2 * parseFloat(getComputedStyle(e).lineHeight)")
        assert chips.evaluate_all(
            "els => els.every(e => e.scrollWidth <= e.clientWidth && e.scrollHeight <= e.clientHeight)"
        )
        assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
    finally:
        page.close()
