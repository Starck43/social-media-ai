"""Saved result actions: actual shared templates, shell and partial loader; synthetic data only."""

import os
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from app.web.deps import templates
from app.web.result_answers import MAX_CHARS, describe

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def render(mode="analysis", delete=True, text="Текст первого результата", run=30):
    def result(number):
        return {
            "id": number,
            "run_id": run,
            "analysis_summary": text if number == 1 else "Другой ответ",
            "display_title": f"Отчёт {number}",
            "sentiment": {"score": None},
            "coverage": {"incomplete": False},
            "content_statistics": {},
            "raw_posts": [],
        }

    return templates.env.get_template("web/_task_results_content.html").render(
        task={"id": 17, "title": "Отчёты", "href": "/web/tasks/17"},
        mode=mode,
        conclusions=[result(1), result(2)],
        digests=[{"id": 9, "run_id": run, "content": text}],
        can_delete_analysis=delete,
        csrf="synthetic",
    )


@pytest.mark.parametrize("mode", ["analysis", "collection"])
@pytest.mark.parametrize("delete", [True, False])
def test_actions_scoped_to_row_and_permission(mode, delete):
    soup = BeautifulSoup(render(mode, delete), "html.parser")
    cards = soup.select("[data-result-conclusion]")
    assert len(cards) == 2
    assert "Открыть в аналитике" not in soup.get_text()
    for i, card in enumerate(cards, 1):
        head = card.select_one("header")
        assert head.select_one("button[data-answer-copy][title] svg")
        assert head.select_one('[data-popover-trigger][aria-haspopup="menu"] svg')
        assert not head.select('[role="menuitem"][href$="/xlsx"]')
        assert {a["href"].split("/")[-1] for a in head.select("[download]")} == {"pdf", "docx"}
        assert all(f"/export/analysis/30/{i}/" in a["href"] for a in head.select("[download]"))
        form = head.select_one("form[data-task-results-item-delete]")
        assert bool(form) == delete
        if delete:
            assert (form["method"], form["action"]) == ("post", "/web/tasks/17/results/delete")
            assert {e["name"]: e["value"] for e in form.select("input")} == {
                "_csrf": "synthetic",
                "kind": "analysis",
                "item_id": str(i),
                "confirm": "yes",
            }


def test_copy_only_without_export_and_digest_header():
    soup = BeautifulSoup(render(text="с" * (MAX_CHARS + 1)), "html.parser")
    for selector in ("[data-result-conclusion='1']", "[data-result-digest]"):
        row = soup.select_one(selector)
        assert row.select_one("header [data-answer-copy]")
        assert not row.select_one("[data-popover-trigger]")
        assert "слишком велик для экспорта" in row.get_text()
    assert not BeautifulSoup(render(run=None), "html.parser").select("[download]")


@pytest.mark.parametrize(
    ("width", "drawer", "dark"),
    [(1440, False, False), (1440, False, True), (390, True, False), (390, True, True), (720, False, True)],
)
def test_toolbar_download_copy_and_escape(width, drawer, dark):
    table = "| Город | Сумма |\n| --- | --- |\n| Киров | 100 |"
    partial = render(text=table)
    dialog = templates.env.get_template("web/_task_results_modal.html").render()
    css = "\n".join(
        (ROOT / "app/static/css" / f).read_text() for f in ["theme.css", "ui.css", "shell.css", "task-results.css"]
    )
    js = "\n".join((ROOT / "app/static/js" / f).read_text() for f in ["shell.js", "task-results-modal.js"])
    open_btn = '<a href="/web/tasks/17/results" data-task-results-open="/web/tasks/17/results">Результаты</a>'
    html = (
        f'<!doctype html><html class="{"dark" if dark else ""}"><meta charset="utf-8"><style>{css}</style>'
        f'<body class="ui-shell">{open_btn + dialog if drawer else partial}<script>{js}</script></body></html>'
    )
    requests = []

    def route_handler(route):
        req = route.request
        requests.append((req.method, req.url))
        if "/export/" in req.url:
            route.fulfill(
                body="test only",
                content_type="application/octet-stream",
                headers={"Content-Disposition": 'attachment; filename="report.xlsx"'},
            )
        else:
            route.fulfill(body=partial if "partial=1" in req.url else html, content_type="text/html")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(
            viewport={"width": width, "height": 850},
            has_touch=drawer,
            permissions=["clipboard-read", "clipboard-write"],
        )
        page.route("**/*", route_handler)
        page.goto("https://results.test/web/tasks" + ("" if drawer else "/17/results"))
        if drawer:
            page.get_by_role("link", name="Результаты").tap()
        row = page.locator('[data-result-conclusion="1"]')
        trigger = row.get_by_role("button", name="Скачать в формате")
        copy = row.get_by_role("button", name="Копировать ответ")
        expect(trigger).to_be_visible()
        if width <= 767:
            for button in (copy, trigger, row.locator("[data-task-results-item-delete] button")):
                box = button.bounding_box()
                assert box["width"] >= 44 and box["height"] >= 44
                assert 0 <= box["x"] and box["x"] + box["width"] <= width
        if drawer:
            trigger.tap()
        else:
            trigger.focus()
            trigger.press("Enter" if dark else "ArrowDown")
            expect(row.get_by_role("menuitem").first).to_be_focused()
        menu = row.get_by_role("menu")
        expect(menu).to_be_visible()
        rect = menu.bounding_box()
        assert 0 <= rect["x"] and rect["x"] + rect["width"] <= width
        row.get_by_role("menuitem").first.focus()
        page.keyboard.press("End")
        expect(row.get_by_role("menuitem").last).to_be_focused()
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        expect(trigger).to_be_focused()
        if drawer:
            expect(page.locator("[data-task-results-modal]")).to_be_visible()
        (copy.tap if drawer else copy.click)()
        expect(row.get_by_role("status")).to_have_text("Ответ скопирован")
        assert page.evaluate("navigator.clipboard.readText()") == describe("analysis", {"analysis_summary": table}).text
        trigger.click()
        with page.expect_download() as result:
            row.get_by_role("menuitem", name="Таблица Excel (.xlsx)").click()
        assert "/export/analysis/30/1/" in result.value.url
        expect(menu).to_be_hidden()
        assert all(method == "GET" for method, _ in requests)
        browser.close()
