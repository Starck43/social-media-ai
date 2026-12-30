"""Navigation from the source catalog uses the ordinary task editor, including nested dialogs."""

from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from app.core import database
from app.services.workspace import task_hub
from app.web import task_editor
from tests.unit_web.test_p22_t30_discovery_sandbox import ROOT, _make_client

__source_only__ = True

PARENT = "/web/sources?source_filter=attention&source_query=A%2BB&x=1&x=2#connect"


@pytest.fixture
def editor(monkeypatch):
    client = _make_client(monkeypatch)
    menu = {
        "platforms": {"vk": "ВКонтакте", "telegram": "Telegram"},
        "sources": [
            {"id": 2939, "name": "Местные новости", "platform": "vk", "source_type": "group", "query_anchor": False},
            {"id": 17, "name": "Другой канал", "platform": "telegram", "query_anchor": False},
        ],
        "connections": [],
        "scenarios": [],
        "can_create_scenario": False,
        "can_digest": False,
    }
    monkeypatch.setattr(task_editor, "editor_options", AsyncMock(return_value=menu))
    monkeypatch.setattr(task_hub, "workspace_owner_id", AsyncMock(return_value=8))
    monkeypatch.setattr(task_hub, "members", AsyncMock(return_value=[]))
    return client


def test_page_and_validation_keep_the_exact_source_parent(editor):
    page = editor.get("/web/tasks/new", params={"source_id": 2939, "return_to": PARENT})
    assert page.status_code == 200
    soup = BeautifulSoup(page.text, "html.parser")
    form = soup.select_one("form[data-task-editor]")
    assert [el["value"] for el in form.select('[name="source_ids"][checked]')] == ["2939"]
    assert form.select_one('[name="platforms"][checked]')["value"] == "vk"
    assert form.select_one('[name="task_type"][checked]')["value"] == "social"
    for key in ("status", "priority", "visibility"):
        assert len(form.select(f'[name="{key}"]')) == 1
    assert not soup.select("[data-create-pill-field]")
    assert form.select_one("[data-drawer-close]")["href"] == PARENT
    assert parse_qs(urlsplit(form["action"]).query)["return_to"] == [PARENT]
    retry = editor.post(form["action"], data={"_csrf": "ok", "due_date": "invalid", "source_ids": "2939"})
    assert retry.status_code == 422
    retry_form = BeautifulSoup(retry.text, "html.parser").select_one("form[data-task-editor]")
    assert retry_form["action"] == form["action"]
    assert retry_form.select_one("[data-drawer-close]")["href"] == PARENT
    cancel = editor.post(form["action"], data={"_csrf": "ok", "cancel": "1"}, follow_redirects=False)
    assert cancel.status_code == 303 and cancel.headers["location"] == PARENT
    assert editor.get("/web/tasks/new?source_id=404").status_code == 404


@pytest.mark.parametrize("embedded", [False, True])
def test_source_save_closes_the_frame_or_returns_to_filtered_catalog(editor, monkeypatch, embedded):
    session = NS(begin=nullcontext)
    monkeypatch.setattr(database, "async_session_maker", lambda: nullcontext(session))
    create = AsyncMock(return_value=NS(id=13, version=1))
    publish = AsyncMock(return_value=None)
    monkeypatch.setattr(task_hub, "create_task", create)
    monkeypatch.setattr(task_editor, "prepare_plan", publish)
    response = editor.post(
        "/web/tasks/new",
        params={"return_to": PARENT, "embedded": int(embedded)},
        data={
            "_csrf": "ok",
            "title": "Обзор",
            "intent": "publish",
            "task_type": "social",
            "platforms": "vk",
            "source_ids": "2939",
            "start_date": "2026-12-01",
            "window_type": "since",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == ("/web/tasks/13?embedded=1&close=1" if embedded else PARENT)
    create.assert_awaited_once()
    publish.assert_awaited_once()
    assert publish.await_args.args[2].getlist("source_ids") == ["2939"]
    assert publish.await_args.kwargs["direct_publish"] is True


def test_source_parent_only_accepts_local_source_pages():
    from app.web.source_navigation import source_parent

    assert source_parent(PARENT) == PARENT
    detail = "/web/sources/2939?return_to=%2Fweb%2Fsources"
    assert source_parent(detail) == detail
    wizard = "/web/sources/dialog?platform=vk"
    assert source_parent(wizard) is None
    assert source_parent(wizard, after_delete=True) == wizard
    for unsafe in (
        "https://evil.invalid/web/sources",
        "//evil.invalid/web/sources",
        "/web/sources/2939/dialog",
        "/web/sources/../logout",
        "/web/sources/%2e%2e/logout",
        "/web/sources?#\r\n",
        "/web/sources\\evil",
        "/web/sources-other",
    ):
        assert source_parent(unsafe) is None


def test_source_prefill_wins_over_stale_wizard_and_close_keeps_filters(editor):
    root = "https://app.invalid"
    html = editor.get("/web/tasks/new", params={"source_id": 2939, "return_to": PARENT, "embedded": 1}).text
    scripts = ROOT / "app/static/js"
    template = (ROOT / "app/web/templates/web/_sources_dialog.html").read_text()
    launcher = (
        '<a href="/web/tasks/new?source_id=2939" data-unified-task-editor>Создать задачу</a>'
        "<dialog data-unified-editor-dialog><iframe></iframe></dialog>"
        + template
        + '<script src="/static/js/sources-dialog.js"></script><script src="/static/js/task-editor-dialog.js"></script>'
    )
    opened = []

    def respond(route):
        url = urlsplit(route.request.url)
        if url.hostname != "app.invalid":
            return route.fulfill(content_type="application/javascript", body="window.tailwind = {};")
        if url.path == "/web/sources":
            return route.fulfill(content_type="text/html; charset=utf-8", body=launcher)
        if url.path == "/web/tasks/new":
            opened.append(parse_qs(url.query))
            return route.fulfill(content_type="text/html; charset=utf-8", body=html)
        if url.path.startswith("/static/js/") and (scripts / url.path.split("/")[-1]).is_file():
            return route.fulfill(path=scripts / url.path.split("/")[-1])
        return route.fulfill(status=204)

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.set_default_timeout(5000)
        page.route("**/*", respond)
        page.goto(root + PARENT)
        page.evaluate(
            """sessionStorage.setItem("task-wizard-draft:new",
                JSON.stringify({task_type:"social", platforms:["telegram"], source_ids:["17"]}))"""
        )
        page.locator("[data-unified-task-editor]").click()
        frame = page.frame_locator("[data-unified-editor-dialog] iframe")
        expect(frame.locator("[data-task-summary]")).to_contain_text("Местные новости")
        assert opened == [{"source_id": ["2939"], "return_to": [PARENT], "embedded": ["1"]}]
        expect(frame.locator('[name="source_ids"][value="2939"]')).to_be_checked()
        expect(frame.locator('[name="source_ids"][value="17"]')).not_to_be_checked()
        save = frame.locator("[data-task-save]")
        expect(save).to_be_disabled()
        frame.locator("#create-title").fill("Новые сведения")
        expect(save).to_be_enabled()
        frame.locator("button[data-drawer-close]:visible").click()
        expect(frame.locator("[data-unsaved-close-prompt]")).to_be_visible()
        frame.locator("[data-unsaved-stay]").click()
        frame.locator("#create-title").fill("")
        expect(save).to_be_disabled()
        frame.locator("button[data-drawer-close]:visible").click()
        expect(page.locator("[data-unified-editor-dialog]")).not_to_be_visible()
        assert page.url == root + PARENT
        expect(page.locator("[data-unified-task-editor]")).to_be_focused()
        browser.close()


def test_nested_editor_close_preserves_source_dialog_and_sandbox_results():
    """The child requests a refresh after save. Its parent must not resubmit or lose unsaved fields."""
    origin = "https://app.invalid"
    parent = origin + "/web/tasks/new?embedded=1"
    hits = []
    script = ROOT / "app/static/js/task-editor-dialog.js"
    dialog = '<dialog data-unified-editor-dialog><iframe></iframe></dialog><script src="/dialog.js"></script>'
    pages = {
        "/web/tasks/new": (
            '<input name="draft"><dialog id="source-detail-dialog">'
            '<a data-unified-task-editor href="/web/tasks/legacy/agent/8">Задача</a></dialog>'
            '<script>document.querySelector("dialog").showModal()</script>' + dialog
        ),
        "/web/tasks/discovery/sandbox": (
            '<section data-vk-sandbox><form data-sandbox-handoff action="/web/tasks/new" target="_top">'
            '<input name="queries" value="Запрос"><input name="candidates" value="42" type="checkbox">'
            "<button>Подставить в задачу</button></form></section>" + dialog
        ),
    }

    def respond(route):
        url = urlsplit(route.request.url)
        if url.path == "/dialog.js":
            return route.fulfill(path=script)
        if url.path == "/web/tasks/legacy/agent/8" or "queries" in parse_qs(url.query):
            hits.append(parse_qs(url.query))
            return route.fulfill(
                content_type="text/html",
                body="""<button onclick="parent.postMessage({type:'task-editor-close',refresh:true},location.origin)">
                Save</button>""",
            )
        return route.fulfill(content_type="text/html; charset=utf-8", body=pages[url.path])

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.set_default_timeout(5000)
        page.route("**/*", respond)
        page.goto(parent)
        page.locator('[name="draft"]').evaluate("input => input.value = 'Не потерять'")
        page.locator("a[data-unified-task-editor]").click()
        page.frame_locator("iframe").get_by_text("Save").click()
        expect(page.locator("[data-unified-editor-dialog]")).not_to_be_visible()
        expect(page.locator("#source-detail-dialog")).to_be_visible()
        expect(page.locator('[name="draft"]')).to_have_value("Не потерять")
        assert page.url == parent
        sandbox = origin + "/web/tasks/discovery/sandbox?run=1"
        page.goto(sandbox)
        page.locator('[name="candidates"]').check()
        page.locator("[data-sandbox-handoff] button").click()
        page.frame_locator("iframe").get_by_text("Save").click()
        expect(page.locator("[data-unified-editor-dialog]")).not_to_be_visible()
        expect(page.locator('[name="candidates"]')).to_be_checked()
        assert page.url == sandbox
        assert hits == [{"embedded": ["1"]}, {"queries": ["Запрос"], "candidates": ["42"], "embedded": ["1"]}]
        browser.close()
