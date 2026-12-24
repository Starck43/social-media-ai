"""Synthetic result HTML, clipboard and downloads. No DB, model, real URL or paid call."""

import os
from io import BytesIO
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services.workspace import task_results_view
from app.web import task_surface
from app.web.deps import templates
from app.web.result_answers import MAX_CHARS, describe

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]
TABLE = "| Город | Смета |\n| --- | --- |\n| Киров | 100 |"
BODY = "## План\n\n**Проверено** [1]\n\n---\n\n- Найти\n- Проверить\n\n" + TABLE
WEB = {
    "run_id": 35,
    "summary": BODY,
    "fetched": 1,
    "citations": [{"index": 1, "title": "Источник", "url": "https://example.org/source"}],
    "uncertainty": [],
    "uncited": [],
    "refusals": [],
}
TASK = {"id": 17, "title": "Проверка", "href": "/web/tasks/17", "can_edit": False}


def payload():
    return {"mode": "web", "task": TASK, "web_research": [WEB.copy()], "conclusions": [], "digests": []}


def content(data):
    return templates.env.get_template("web/_task_results_content.html").render(**data)


def test_formatting_and_table_choice():
    soup = BeautifulSoup(content(payload()), "html.parser")
    assert soup.select_one(".task-answer-markdown h2").text == "План"
    assert soup.select_one(".task-answer-markdown strong").text == "Проверено"
    assert soup.select_one(".task-answer-markdown hr")
    assert len(soup.select(".task-answer-markdown li")) == 2
    assert soup.select_one(".task-answer-markdown td").text == "Киров"
    assert soup.select_one('a[download][href$="/xlsx"]')
    assert not describe("web", dict(WEB, summary="Обычный текст")).table
    assert not describe("web", dict(WEB, summary=TABLE + "\n\n" + TABLE)).table
    assert not describe("web", dict(WEB, summary="x" * (MAX_CHARS + 1))).formats


def test_output_limit_disclosures_reach_page_copy_and_export():
    data = payload()
    item = data["web_research"][0]
    item["uncertainty"] = ["provider_output_limit", "stored_output_limit"]
    answer = describe("web", item)
    page = BeautifulSoup(content(data), "html.parser").get_text(" ", strip=True)
    for label in (
        "Ответ неполный: модель достигла лимита вывода.",
        "Ответ неполный: сохранена только часть текста.",
    ):
        assert label in page
        assert label in answer.text and label in answer.document
    assert "Длинные страницы прочитаны частично." not in page
    assert answer.fingerprint != describe("web", WEB).fingerprint


def test_noninteractive_markup_and_explicit_citations():
    sample = "<aside>Сноска</aside> ![Фото](https://example.org/photo) [Перейти](https://example.org)"
    rendered = BeautifulSoup(describe("web", dict(WEB, summary=sample)).html, "html.parser")
    assert rendered.find("aside") is None and rendered.find("img") is None
    assert any(a.get("href", "").startswith("https://example.org") for a in rendered.find_all("a"))
    assert "[1] Источник · https://example.org/source" in describe("web", WEB).text


@pytest.mark.parametrize(
    "kind,section,field",
    [("analysis", "conclusions", "analysis_summary"), ("digest", "digests", "content")],
)
def test_saved_summaries_are_bound_to_kind_item_and_run(kind, section, field):
    from app.web.result_answers import find_answer

    item = {"run_id": 5, "id": 6, field: "**Сводка**", "coverage": {"incomplete": True}}
    data = {section: [item]}
    answer = describe(kind, item)
    assert "<strong>Сводка</strong>" in answer.html
    assert find_answer(data, kind, 5, 6, answer.fingerprint) == answer
    assert find_answer(data, kind, 5, 7, answer.fingerprint) is None
    assert find_answer(data, "web", 5, 5, answer.fingerprint) is None
    if kind == "analysis":
        assert "Неполный анализ" in answer.document


@pytest.fixture
def client(monkeypatch):
    data = payload()
    calls = []

    async def visible(task_id, **kwargs):
        calls.append(task_id)
        if not data.get("permitted", True):
            raise PermissionError
        return data if task_id == TASK["id"] else dict(data, web_research=[])

    monkeypatch.setattr(task_results_view, "task_results_payload", visible)
    app = FastAPI()
    app.include_router(task_surface.router, prefix="/web")
    return TestClient(app), data, calls


@pytest.mark.parametrize("fmt", ["pdf", "docx", "xlsx"])
def test_open_real_download(client, fmt):
    http, data, calls = client
    href = BeautifulSoup(content(data), "html.parser").select_one(f'a[download][href$="/{fmt}"]')["href"]
    downloaded = http.get(href)
    assert downloaded.status_code == 200
    assert downloaded.headers["cache-control"] == "private, no-store"
    assert downloaded.headers["content-disposition"].endswith(f'.{fmt}"')
    assert calls == [17]
    stream = BytesIO(downloaded.content)
    if fmt == "docx":
        from docx import Document

        text = "\n".join(p.text for p in Document(stream).paragraphs)
    elif fmt == "pdf":
        from pypdf import PdfReader

        text = "\n".join(page.extract_text() for page in PdfReader(stream).pages)
    else:
        from openpyxl import load_workbook

        wb = load_workbook(stream)
        ws = wb.active
        assert "https://example.org/source" in wb["Источники и ограничения"]["A1"].value
        assert [[c.value for c in row] for row in ws] == [["Город", "Смета"], ["Киров", "100"]]
        assert all(c.data_type == "s" for row in ws for c in row)
        return
    assert "Проверено" in text and "https://example.org/source" in text
    assert "**Проверено**" not in text


def test_export_uses_current_visible_result_and_exact_revision(client):
    http, data, calls = client
    href = BeautifulSoup(content(data), "html.parser").select_one('a[download][href$="/docx"]')["href"]
    assert http.get(href.replace("/17/", "/42/")).status_code == 404
    assert http.get(href.replace("/35/35/", "/34/35/")).status_code == 404
    data["web_research"][0]["summary"] += " ещё"
    assert http.get(href).status_code == 404
    data["web_research"] = []
    assert http.get(href).status_code == 404
    data["permitted"] = False
    assert http.get(href).status_code == 403
    assert calls == [42, 17, 17, 17, 17]


@pytest.mark.parametrize("width,drawer", [(1440, False), (390, True)])
def test_browser_answer_and_clipboard(width, drawer):
    from playwright.sync_api import expect, sync_playwright

    data = payload()
    partial = content(data)
    shell = templates.env.get_template("web/_task_results_modal.html").render()
    js = (ROOT / "app/static/js/task-results-modal.js").read_text()
    css = (ROOT / "app/static/css/task-results.css").read_text()
    body = (
        '<a href="/web/tasks/17/results" data-task-results-open="/web/tasks/17/results">Открыть</a>' + shell
        if drawer
        else partial
    )
    markup = f'<!doctype html><meta charset="utf-8"><style>{css}</style>{body}<script>{js}</script>'
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(
            viewport={"width": width, "height": 850}, permissions=["clipboard-read", "clipboard-write"]
        )
        page.route(
            "**/*",
            lambda route: route.fulfill(
                content_type="text/html", body=partial if "partial=1" in route.request.url else markup
            ),
        )
        page.goto("https://results.test/web/tasks")
        if drawer:
            page.get_by_text("Открыть", exact=True).click()
            expect(page.locator("[data-task-results-modal]")).to_be_visible()
        expect(page.locator(".task-answer-markdown strong")).to_have_text("Проверено")
        page.get_by_role("button", name="Копировать ответ").click()
        expect(page.locator("[data-answer-feedback]")).to_have_text("Ответ скопирован")
        assert BODY in page.evaluate("navigator.clipboard.readText()")
        assert page.locator(".task-answer-markdown").evaluate("el => el.clientWidth <= window.innerWidth")
        browser.close()
