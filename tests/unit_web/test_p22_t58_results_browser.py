"""Chromium: real templates and drawer JavaScript, simulated HTTP responses."""

from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def _content(mode, *, empty=False):
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    env.filters["ui_label"] = str
    post = dict(id=1, title="Публикация", text="Собранный текст", metrics={})
    conclusion = dict(
        id=1,
        analysis_summary="Вывод по публикации",
        content_statistics={},
        sentiment={"score": None},
        coverage={"incomplete": False},
        raw_posts=[],
        raw_posts_count=0,
    )
    content = env.get_template("web/_task_results_content.html").render(
        task=dict(id=12, title="Задача", href="/web/tasks/12", can_edit=True),
        mode=mode,
        mode_label="Результаты",
        can_delete_results=True,
        csrf="signed-csrf-token",
        conclusions=[conclusion] if mode == "analysis" and not empty else [],
        collected_items=[post] if mode == "collection" and not empty else [],
        digests=[],
        unanalyzed_items=[],
        run_count=1,
    )
    return env, content


@pytest.mark.parametrize("mode", ["analysis", "collection"])
@pytest.mark.parametrize("dark,width", [(False, 390), (True, 1440)])
def test_drawer_confirms_deletion_and_refreshes_in_place(mode, dark, width):
    env, content = _content(mode)
    _, empty = _content(mode, empty=True)
    modal = env.get_template("web/_task_results_modal.html").render()
    confirm = env.get_template("web/_confirm.html").render()
    css = "\n".join((ROOT / "app/static/css" / f).read_text() for f in ("theme.css", "ui.css", "task-results.css"))
    confirm_js = (ROOT / "app/static/js/ui-confirm.js").read_text()
    js = (ROOT / "app/static/js/task-results-modal.js").read_text()
    html = f'<!doctype html><html class="{"dark" if dark else ""}"><head><style>{css}</style></head><body><a id="opener" href="/web/tasks/12/results" data-task-results-open="/web/tasks/12/results">Результаты</a>{modal}{confirm}<script>{confirm_js}</script><script>{js}</script></body></html>'
    posted = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page(viewport={"width": width, "height": 850})

        def route_response(route):
            request = route.request
            if request.method == "POST":
                assert request.url.endswith("/web/tasks/12/results/delete")
                posted.append(request.post_data)
                # Fetch sends multipart FormData; inspect its individual fields below.
                assert 'name="_csrf"' in request.post_data and "signed-csrf-token" in request.post_data
                assert 'name="confirm"' in request.post_data and "yes" in request.post_data
                assert ("all" if mode == "analysis" else "collected") in request.post_data
                route.fulfill(status=200, content_type="application/json", body='{"removed":1}')
            elif "partial=1" in request.url:
                route.fulfill(content_type="text/html", body=empty if posted else content)
            else:
                route.fulfill(content_type="text/html", body=html)

        page.route("http://results.test/**", route_response)
        page.goto("http://results.test/web/tasks")
        page.locator("#opener").click()
        drawer = page.locator("[data-task-results-modal]")
        expect(drawer).to_have_attribute("open", "")
        label = "Очистить результаты" if mode == "analysis" else "Удалить собранные данные"
        clear = page.get_by_role("button", name=label, exact=True)
        expect(clear).to_be_visible()
        if width <= 767:
            box = clear.bounding_box()
            assert box["height"] >= 44
            assert 0 <= box["x"] and box["x"] + box["width"] <= width
        clear.click()
        assert not posted
        page.locator("[data-confirm-accept]").click()
        expect(page.locator("[data-task-results-delete]")).to_have_count(0)
        expect(drawer).to_have_attribute("open", "")
        assert len(posted) == 1
        assert page.url == "http://results.test/web/tasks"
        browser.close()
