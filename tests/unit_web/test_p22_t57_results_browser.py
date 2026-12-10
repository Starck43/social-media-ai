"""Chromium exercises real templates/styles/JS with a simulated HTTP results response."""

from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def _fixture_page(dark):
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    env.filters["ui_label"] = lambda value: value
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    post = dict(
        id=1,
        external_id="post1",
        title="Публикация",
        text="Текст публикации",
        metrics={"reactions": 4, "comments": 1},
        reaction_people=[dict(name="Анна", label="Нравится")],
        saved_comments=[dict(author_name="Иван", text="Сохранённый комментарий")],
    )
    conclusion = dict(
        id=1,
        display_title="Вывод",
        analysis_summary="Сводка\n" * 100,
        content_statistics={},
        sentiment={"score": None},
        coverage={"incomplete": False},
        raw_posts=[post],
        raw_posts_count=1,
    )
    content = env.get_template("web/_task_results_content.html").render(
        task=dict(id=2, title="Задача", href="/web/tasks/2", can_edit=False),
        mode="analysis",
        conclusions=[conclusion],
        digests=[],
        unanalyzed_items=[],
        run_count=1,
    )
    css = "\n".join((ROOT / "app/static/css" / f).read_text() for f in ("theme.css", "ui.css", "task-results.css"))
    modal = env.get_template("web/_task_results_modal.html").render()
    js = (ROOT / "app/static/js/task-results-modal.js").read_text()
    # Real pages load Tailwind from CDN (web/base.html); mirror the one utility the
    # results template relies on so summary line breaks render as in production.
    html = f"""<!doctype html><html class="{'dark' if dark else ''}"><head><meta charset="utf-8"><style>{css}.whitespace-pre-line{{white-space:pre-line}}</style></head>
    <body class="ui-shell"><a href="/web/tasks/2/results" data-task-results-open="/web/tasks/2/results" id="opener">Результаты</a>
    {modal}<script>{js}</script></body></html>"""
    return html, content


@pytest.mark.parametrize("width", [390, 768, 1440])
@pytest.mark.parametrize("dark", [False, True])
def test_results_drawer_geometry_disclosures_and_close(width, dark):
    html, content = _fixture_page(dark)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page(viewport={"width": width, "height": 850})
        page.route(
            "http://results.test/**",
            lambda route: route.fulfill(
                status=200, content_type="text/html", body=content if "partial=1" in route.request.url else html
            ),
        )
        page.goto("http://results.test/web/tasks")
        page.locator("#opener").click()
        modal = page.locator("[data-task-results-modal]")
        expect(modal).to_have_attribute("open", "")
        expect(page.get_by_text("Вывод", exact=True)).to_be_visible()
        box = modal.bounding_box()
        assert box is not None
        if width <= 640:
            assert abs(box["x"]) < 2
            assert abs(box["width"] - width) < 2
            assert abs(box["height"] - 850) < 2
        else:
            left = box["x"]
            right = width - (box["x"] + box["width"])
            top = box["y"]
            bottom = 850 - (box["y"] + box["height"])
            assert abs(left - right) < 2 and left > 0
            assert abs(top - bottom) < 2 and top > 0
            assert box["width"] < width and box["height"] < 850
        assert page.locator("[data-results-sort]").count() == 0
        assert (
            page.locator(".task-result-conclusion").evaluate("(el) => getComputedStyle(el).backgroundColor")
            == "rgba(0, 0, 0, 0)"
        )
        body = page.locator("[data-task-results-modal-body]")
        assert body.evaluate("(el) => el.scrollHeight > el.clientHeight")
        page.locator("[data-raw-posts-drawer] > summary").click()
        page.get_by_text("Реакции: 4", exact=True).click()
        expect(page.get_by_text("Анна", exact=True)).to_be_visible()
        expect(page.locator('.task-result-engagement-body [aria-label="Нравится"]')).to_be_visible()
        page.get_by_text("Комментарии: 1", exact=True).click()
        expect(page.get_by_text("Сохранённый комментарий", exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        expect(modal).not_to_have_attribute("open", "")
        expect(page.locator("#opener")).to_be_focused()
        page.locator("#opener").click()
        page.get_by_role("button", name="Закрыть результаты", exact=True).click()
        expect(modal).not_to_have_attribute("open", "")
        browser.close()
