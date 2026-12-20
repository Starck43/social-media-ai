"""Render existing monitoring controls through the shared confirmation form; no database."""

import os
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]
ENV = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
ENV.filters["human_dt"] = lambda value, tz=None: str(value)
ENV.filters["ui_label"] = str
SELECTOR = "form[data-task-results-delete], form[data-task-results-item-delete]"


def render(mode, *, bulk=False, analysis=False, collected=False):
    digest_only = mode == "digest_fixture"
    if digest_only:
        mode = "analysis"
    return ENV.get_template("web/_task_results_content.html").render(
        task={"id": 12, "title": "Synthetic task", "status": "done", "can_edit": True},
        csrf="fixture-csrf",
        mode=mode,
        mode_label="Results",
        run_count=1,
        conclusions=(
            []
            if digest_only
            else [
                {
                    "id": 41,
                    "analysis_summary": "Test conclusion",
                    "content_statistics": {},
                    "sentiment": {"score": None},
                    "coverage": {"incomplete": False},
                    "raw_posts": [],
                    "raw_posts_count": 0,
                }
            ]
        ),
        collected_items=[] if digest_only else [{"id": 72, "title": "Test publication", "text": "Text", "metrics": {}}],
        digests=[{"id": 81, "content": "Saved digest", "raw_posts": []}] if digest_only else [],
        unanalyzed_items=[],
        web_research=[{"run_id": 35, "summary": "Unrelated test web answer"}] if mode == "web" else [],
        correspondence_groups=[],
        can_delete_results=bulk,
        can_delete_analysis=analysis,
        can_delete_collected=collected,
    )


def fields(form):
    return {node["name"]: node["value"] for node in form.select("input")}


@pytest.mark.parametrize(
    "mode,bulk,analysis,collected,expected",
    [
        ("analysis", True, True, False, [("all", None), ("analysis", "41")]),
        ("collection", True, True, True, [("collected", None), ("collected", "72"), ("analysis", "41")]),
        ("analysis", False, False, False, []),
        ("collection", False, False, False, []),
        ("web", True, True, True, []),
        ("correspondence", True, True, True, []),
        ("digest_fixture", True, True, True, []),
    ],
)
def test_existing_monitoring_payloads_confirmation_and_eligibility(mode, bulk, analysis, collected, expected):
    html = render(mode, bulk=bulk, analysis=analysis, collected=collected)
    forms = BeautifulSoup(html, "html.parser").select(SELECTOR)
    assert len(forms) == len(expected)
    for form, (kind, item_id) in zip(forms, expected):
        assert form["method"] == "post"
        assert form["action"] == "/web/tasks/12/results/delete"
        payload = {"_csrf": "fixture-csrf", "kind": kind, "confirm": "yes"}
        if item_id is not None:
            payload["item_id"] = item_id
            assert "data-task-results-item-delete" in form.attrs
            assert form.button["aria-label"] == "Удалить"
            assert ("task-result-delete-btn--compact" in form.button["class"]) == (kind == "collected")
            assert form["data-confirm-title"] == (
                "Удалить вывод анализа?" if kind == "analysis" else "Удалить публикацию?"
            )
        else:
            assert "data-task-results-delete" in form.attrs
            assert form["data-confirm-title"] == "Удалить данные задачи?"
        assert fields(form) == payload
        assert form["data-confirm-label"] == "Удалить"
        assert "Восстановить" in form["data-confirm"]


def test_monitoring_modal_cancel_and_confirm_share_existing_dialog():
    from playwright.sync_api import expect, sync_playwright

    before, after = render("analysis", analysis=True), render("analysis")
    modals = ENV.get_template("web/_task_results_modal.html").render() + ENV.get_template("web/_confirm.html").render()
    scripts = "\n".join(
        (ROOT / "app/static/js" / name).read_text() for name in ("ui-confirm.js", "task-results-modal.js")
    )
    css = "\n".join(
        (ROOT / "app/static/css" / name).read_text() for name in ("theme.css", "ui.css", "task-results.css")
    )
    opener = '<a href="/web/tasks/12/results" data-task-results-open="/web/tasks/12/results" id="opener">Open</a>'
    shell = f'<!doctype html><meta charset="utf-8"><style>{css}</style>{opener}{modals}<script>{scripts}</script>'
    posts = []

    def respond(route):
        request = route.request
        if request.method == "POST":
            assert request.url.endswith("/web/tasks/12/results/delete")
            assert 'name="item_id"' in request.post_data and "41" in request.post_data
            assert 'name="kind"' in request.post_data and "analysis" in request.post_data
            assert 'name="_csrf"' in request.post_data and "fixture-csrf" in request.post_data
            posts.append(request.url)
            route.fulfill(content_type="application/json", body='{"removed":1}')
        elif "partial=1" in request.url:
            route.fulfill(content_type="text/html", body=after if posts else before)
        else:
            route.fulfill(content_type="text/html", body=shell)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": 390, "height": 850})
        page.route("https://results.test/**", respond)
        page.goto("https://results.test/web/tasks")
        page.locator("#opener").click()
        button = page.locator("form[data-task-results-item-delete] button")
        button.click()
        expect(page.get_by_text("Удалить вывод анализа?", exact=True)).to_be_visible()
        assert not posts
        page.keyboard.press("Escape")
        expect(button).to_be_visible()
        assert not posts
        button.click()
        page.locator("[data-confirm-accept]").click()
        expect(page.locator(SELECTOR)).to_have_count(0)
        expect(page.locator("[data-task-results-modal]")).to_have_attribute("open", "")
        assert len(posts) == 1
        browser.close()
