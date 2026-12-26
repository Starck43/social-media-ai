"""Browser regression for the permitted sources shown in both task summaries."""

import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.unit_web.test_p22_t62_engagement_browser import _templates
from tests.unit_web.test_p22_t135_task_context import render

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]
NAME = 'Анна <strong id="injected-source-markup">Фикстура</strong>'
QUERY = "Поиск по фразам: " + "ДлинноеНазваниеБезПробелов" * 12
UNAVAILABLE_NAME = "Имя, не входящее в разрешённую проекцию"
SOURCES = [
    {"name": NAME, "source_type": "user", "source_type_label": "Пользователь"},
    {"name": "Команда, обсуждения", "source_type": "chat", "source_type_label": "Чат"},
    {"name": QUERY, "source_type": "search", "source_type_label": "Поиск"},
]


def _summaries(surface, sources):
    task = {
        "id": 135,
        "title": "Синтетическая задача",
        "href": "/web/tasks/135",
        "source_names": [UNAVAILABLE_NAME],
        "sources": sources,
    }
    if surface == "card":
        task.update(task_type_label="Мониторинг соцсетей", plan_values={"task_type": "social", "cron_expr": "@once"})
        return render(task_overrides=task, methodology_state="unconfigured")
    results = (
        _templates()
        .get_template("web/_task_results_content.html")
        .render(
            task=task,
            mode="analysis",
            conclusions=[],
            digests=[],
            unanalyzed_items=[],
            run_count=1,
        )
    )
    css = "".join(f'<link rel="stylesheet" href="/static/css/{name}.css">' for name in ("theme", "ui", "task-results"))
    return (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'{css}<script src="/static/js/theme.js"></script></head><body class="ui-shell"><main class="task-results-standalone">{results}</main></body></html>'
    )


@pytest.mark.parametrize("surface", ["card", "results"])
@pytest.mark.parametrize("width", [390, 1280])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_task_source_summaries_are_structured_and_only_render_projected_sources(surface, width, theme):
    html = {"/allowed": _summaries(surface, SOURCES), "/none": _summaries(surface, [])}
    writes = []

    def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if request.method != "GET":
            writes.append(request.url)
            route.abort()
        elif url.netloc != "task.test":
            route.abort()
        elif url.path in html:
            route.fulfill(content_type="text/html; charset=utf-8", body=html[url.path])
        elif url.path.startswith("/static/"):
            asset = ROOT / "app" / url.path.lstrip("/")
            route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=404)
        else:
            route.fulfill(status=404)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(
            viewport={"width": width, "height": 844}, has_touch=width == 390, color_scheme=theme
        )
        context.route("**/*", serve)
        page = context.new_page()
        page.goto("https://task.test/allowed")
        assert page.locator("html").evaluate("(el) => el.classList.contains('dark')") == (theme == "dark")
        listing = page.locator(".task-source-list")
        entries = listing.locator("li")
        expect(listing).to_be_visible(timeout=1500)
        expect(entries).to_have_count(3)
        heading = page.get_by_text("Источники:", exact=True)
        expect(heading).to_be_visible()
        assert heading.bounding_box()["y"] < entries.first.bounding_box()["y"]
        for entry, source in zip(entries.all(), SOURCES):
            expect(entry).to_have_role("listitem")
            expect(entry.locator(".task-source-list-marker")).to_have_text("—")
            expect(entry.locator(".task-source-list-marker")).to_have_attribute("aria-hidden", "true")
            expect(entry).to_contain_text(source["name"])
            expect(entry).to_contain_text(source["source_type_label"], ignore_case=True)
        expect(page.locator("#injected-source-markup")).to_have_count(0)
        expect(page.get_by_text(UNAVAILABLE_NAME, exact=False)).to_have_count(0)
        assert listing.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")
        page.goto("https://task.test/none")
        expect(page.locator(".task-source-list")).to_have_count(0)
        expect(page.get_by_text("Источники:", exact=True)).to_have_count(0)
        expect(page.get_by_text(UNAVAILABLE_NAME, exact=False)).to_have_count(0)
        assert not writes
        browser.close()
