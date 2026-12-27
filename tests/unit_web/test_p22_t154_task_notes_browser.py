"""Real task card, shell and browser scripts with a synthetic notes transport."""

import os
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.unit_web.test_p22_t135_task_context import ROOT, render

__source_only__ = True


@pytest.mark.parametrize("width,theme", [(1440, "light"), (1440, "dark"), (390, "light"), (390, "dark")])
def test_save_draft_history_and_link(width, theme):
    html = render(query={"tab": "manage"}, task_overrides={"visibility": "shared"})
    note_id = str(uuid4())
    draft = "Обсудить <img src=x>\nВторая строка"
    calls = []
    item = {"id": note_id, "team": True, "own": True, "created_at": "сегодня, 15:42", "body": draft}
    posted = {"items": [item], "older": None, "focus": note_id}

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != "task.test":
            route.abort()
        elif url.path == "/web/tasks/135":
            route.fulfill(body=html, content_type="text/html; charset=utf-8")
        elif url.path.startswith("/static/") and url.path.endswith((".js", ".css")):
            path = ROOT / "app" / url.path.lstrip("/")
            if path.is_file():
                route.fulfill(path=path)
            else:
                route.abort()
        elif url.path.endswith("/notes"):
            if req.method == "POST":
                calls.append(req.post_data)
                if len(calls) == 1:
                    route.fulfill(status=404)
                elif len(calls) == 2:
                    route.fulfill(body="login", content_type="text/html")
                elif len(calls) == 3:
                    route.abort()
                else:
                    route.fulfill(json=posted)
            elif parse_qs(url.query).get("note") == [note_id]:
                route.fulfill(json=posted)
            else:
                route.fulfill(status=404)
        else:
            route.fulfill(status=404)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": width, "height": 820}, reduced_motion="reduce")
        page.set_default_timeout(5000)
        page.add_init_script(f"localStorage.setItem('theme', '{theme}')")
        page.route("**/*", serve)
        page.goto("http://task.test/web/tasks/135?tab=manage")
        form = page.locator("[data-note-form]")
        text = form.locator("textarea")
        switch = form.locator('input[role="switch"]')
        save = form.get_by_role("button")
        panel = page.locator("[data-notes-panel]")
        expect(panel).to_be_hidden()
        expect(switch).not_to_be_checked()
        text.fill("  ")
        save.click()
        expect(form.get_by_role("alert")).to_contain_text("Введите текст")
        assert not calls
        text.fill(draft)
        switch.focus()
        page.keyboard.press("Space")
        for n in range(1, 4):
            save.click()
            expect(save).to_be_enabled()
            expect(form.get_by_role("alert")).to_contain_text("Не удалось")
            expect(text).to_have_value(draft)
            expect(switch).to_be_checked()
            expect(panel).to_be_hidden()
            assert len(calls) == n
        save.click()
        expect(panel).to_be_visible()
        assert 'name="team"' in calls[-1] and "fixture-csrf" in calls[-1]
        assert page.locator("#task-notes").evaluate("d => d.matches(':modal')") == (width < 1024)
        entry = panel.locator("article")
        expect(entry).to_be_focused()
        expect(entry).to_be_in_viewport()
        expect(entry.locator("p")).to_have_text(draft)
        expect(entry.locator("img")).to_have_count(0)
        expect(text).to_have_value("")
        expect(switch).not_to_be_checked()
        link = entry.locator("a").evaluate("a => a.href")
        page.keyboard.press("Escape")
        expect(page.locator("[data-notes-open]")).to_be_focused()
        page.goto(link)
        expect(entry).to_be_focused()
        page.keyboard.press("Escape")
        page.locator("[data-notes-open]").click()
        expect(panel.get_by_role("status")).to_contain_text("Не удалось")
        expect(entry).to_have_count(0)
        browser.close()


@pytest.mark.parametrize("width,theme", [(1440, "light"), (1440, "dark"), (390, "light"), (390, "dark")])
def test_thread_reply_edit_and_confirmed_delete_with_no_stub(width, theme):
    html = render(query={"tab": "manage"}, task_overrides={"visibility": "shared"})
    root_id, reply_id = str(uuid4()), str(uuid4())
    parent = {
        "id": root_id, "team": True, "own": True, "can_change": True, "can_reply": True,
        "created_at": "сегодня, 15:42", "body": "<parent> for team", "edit_version": "",
    }
    child = {
        **parent, "id": reply_id, "body": "Answer", "reply": {"id": root_id, "excerpt": parent["body"]},
    }
    calls = []

    def snapshot(route, items, focus=None):
        route.fulfill(json={"items": items, "older": None, "focus": focus})

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != "task.test":
            route.abort()
        elif url.path == "/web/tasks/135":
            route.fulfill(body=html, content_type="text/html; charset=utf-8")
        elif url.path.startswith("/static/") and url.path.endswith((".js", ".css")):
            asset = ROOT / "app" / url.path.lstrip("/")
            route.fulfill(path=asset) if asset.is_file() else route.abort()
        elif url.path.endswith("/notes") and req.method == "GET":
            snapshot(route, [parent], root_id if parse_qs(url.query).get("note") else None)
        elif url.path.endswith("/notes") and req.method == "POST":
            calls.append("reply")
            assert root_id in req.post_data and "fixture-csrf" in req.post_data and 'name="team"' in req.post_data
            snapshot(route, [parent, child], reply_id)
        elif url.path.endswith(reply_id) and req.method == "PATCH":
            calls.append("edit")
            assert "Answer revised" in req.post_data and 'name="edit_version"' in req.post_data
            child.update(body="Answer revised", edited=True, edit_version="2026-01-01T12:00:00+00:00")
            snapshot(route, [parent, child], reply_id)
        elif url.path.endswith(root_id) and req.method == "DELETE":
            calls.append("delete")
            assert "fixture-csrf" in req.post_data
            snapshot(route, [{**child, "reply": None}])
        else:
            route.fulfill(status=404)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": width, "height": 820}, reduced_motion="reduce")
        page.set_default_timeout(5000)
        page.add_init_script(f"localStorage.setItem('theme', '{theme}')")
        page.route("**/*", serve)
        page.goto("http://task.test/web/tasks/135?tab=manage&note=" + root_id)
        panel = page.locator("[data-notes-panel]")
        notes = panel.locator("article")
        expect(notes).to_have_count(1)
        notes.first.get_by_role("button", name="Ответить").click()
        editor = panel.locator("[data-note-editor]")
        expect(editor.locator("textarea")).to_be_focused()
        expect(editor).to_contain_text("Ответ для команды")
        editor.locator("textarea").fill("Answer")
        editor.get_by_role("button", name="Отправить ответ").click()
        expect(notes).to_have_count(2)
        expect(notes.last.locator("[data-note-quote]")).to_have_text("<parent> for team")
        expect(notes.last.locator("img")).to_have_count(0)
        notes.last.get_by_role("button", name="Изменить").click()
        expect(editor.locator("textarea")).to_have_value("Answer")
        editor.locator("textarea").fill("Answer revised")
        editor.get_by_role("button", name="Сохранить изменения").click()
        expect(notes.last.locator(".task-note-body")).to_have_text("Answer revised")
        expect(notes.last.locator("[data-note-edited]")).to_be_visible()

        remove = notes.first.get_by_role("button", name="Удалить")
        remove.click()
        confirm = page.locator("#ui-confirm")
        expect(confirm).to_be_visible()
        confirm.locator("[data-confirm-cancel]").click()
        expect(notes).to_have_count(2)
        assert calls == ["reply", "edit"]
        remove.click()
        confirm.locator("[data-confirm-accept]").click()
        expect(notes).to_have_count(1)
        expect(notes.first.locator("[data-note-quote]")).to_be_hidden()
        expect(panel).not_to_contain_text("<parent> for team")
        expect(panel).not_to_contain_text("Сообщение удалено")
        assert calls == ["reply", "edit", "delete"]
        assert panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        browser.close()
