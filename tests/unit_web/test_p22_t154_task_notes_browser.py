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
        "id": root_id,
        "team": True,
        "own": True,
        "can_change": True,
        "can_reply": True,
        "created_at": "сегодня, 15:42",
        "body": "<parent> for team",
        "edit_version": "",
    }
    child = {
        **parent,
        "id": reply_id,
        "body": "Answer",
        "reply": {"id": root_id, "excerpt": parent["body"]},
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


@pytest.mark.parametrize("width,mode", [(1440, "reply"), (390, "edit")])
def test_notes_keep_draft_in_memory_and_revalidate_on_reopen(width, mode):
    html = render(query={"tab": "manage"}, task_overrides={"visibility": "shared", "has_notes": True})
    first, second = str(uuid4()), str(uuid4())
    initial_version = "2026-01-01T12:00:00+00:00"
    parent = {
        "id": first,
        "team": True,
        "own": True,
        "can_change": True,
        "can_reply": True,
        "created_at": "сегодня, 15:42",
        "body": "Исходный текст",
        "edit_version": initial_version,
    }
    peer = {**parent, "id": second, "team": True, "body": "Другая заметка"}
    calls = []
    reads = []
    unavailable = False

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
        elif "/notes" in url.path and req.method != "GET":
            calls.append((req.method, req.post_data))
            route.fulfill(status=409)
        elif url.path.endswith("/notes"):
            focus = parse_qs(url.query).get("note", [None])[0]
            reads.append(focus)
            if unavailable and focus == first:
                route.fulfill(status=404)
            else:
                route.fulfill(
                    json={
                        "items": [peer] if unavailable else [parent, peer],
                        "older": None,
                        "focus": focus,
                    }
                )
        else:
            route.fulfill(status=404)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": width, "height": 820}, reduced_motion="reduce")
        page.set_default_timeout(5000)
        page.route("**/*", serve)
        page.goto("http://task.test/web/tasks/135?tab=manage")
        panel = page.locator("[data-notes-panel]")
        opener = page.locator("[data-notes-open]")
        editor = panel.locator("[data-note-editor]")
        draft = editor.locator("textarea")
        selector = "[data-note-reply]" if mode == "reply" else "[data-note-edit]"
        opener.click()
        panel.locator("article").first.locator(selector).click()
        draft.fill("Мой черновик")
        if width < 1024:
            page.keyboard.press("Escape")
        else:
            panel.locator("[data-task-context-close]").click()
        expect(panel).to_be_hidden()
        expect(draft).to_have_value("")
        expect(panel.locator("[data-note-editor-preview]")).to_be_empty()
        assert not calls

        parent["body"] = "Свежий исходный текст"
        parent["edit_version"] = "2026-01-02T12:00:00+00:00"
        opener.click()
        expect(draft).to_have_value("Мой черновик")
        assert reads[-1] == first
        if mode == "reply":
            expect(panel.locator("[data-note-editor-preview]")).to_have_text(parent["body"])
        else:
            expect(panel.get_by_role("status")).to_contain_text("Заметка изменилась")
            assert not calls
            editor.locator("[data-note-editor-submit]").click()
            expect(panel.get_by_role("status")).to_contain_text("актуальную версию")
            assert len(calls) == 1 and calls[0][0] == "PATCH" and initial_version in calls[0][1]

        other = panel.locator("article").last.locator(selector)
        confirm = page.locator("#ui-confirm")
        initial_calls = len(calls)
        if width >= 1024:
            date_link = panel.locator("article").last.get_by_role("link")
            assert parse_qs(urlsplit(date_link.get_attribute("href")).query)["note"] == [second]
            url_before = page.url
            date_link.click()
            expect(confirm).to_be_visible()
            confirm.locator("[data-confirm-cancel]").click()
            expect(draft).to_have_value("Мой черновик")
            assert page.url == url_before
            assert len(calls) == initial_calls
        other.click()
        expect(confirm).to_be_visible()
        confirm.locator("[data-confirm-cancel]").click()
        expect(draft).to_have_value("Мой черновик")
        editor.locator("[data-note-editor-cancel]").click()
        expect(confirm).to_be_visible()
        confirm.locator("[data-confirm-cancel]").click()
        expect(draft).to_have_value("Мой черновик")
        assert len(calls) == initial_calls

        other.click()
        confirm.locator("[data-confirm-accept]").click()
        expect(draft).to_have_value(peer["body"] if mode == "edit" else "")
        assert len(calls) == initial_calls
        panel.locator("article").first.locator(selector).click()
        draft.fill("Мой черновик")

        unavailable = True
        page.keyboard.press("Escape")
        expect(panel).to_be_hidden()
        opener.click()
        expect(panel.get_by_role("status")).to_contain_text("Черновик не отправлен")
        expect(editor).to_be_hidden()
        expect(draft).to_have_value("")
        expect(panel).not_to_contain_text("Свежий исходный текст")
        panel.locator("[data-notes-latest]").click()
        expect(panel.locator("article")).to_have_count(1)
        assert len(calls) == initial_calls
        if width >= 1024:
            entry = panel.locator("article").first
            entry.locator(selector).click()
            draft.fill("Черновик перед переходом")
            date_link = entry.get_by_role("link")
            href = date_link.evaluate("a => a.href")
            date_link.click()
            expect(confirm).to_be_visible()
            confirm.locator("[data-confirm-accept]").click()
            expect(page).to_have_url(href)
            assert len(calls) == initial_calls
        browser.close()


@pytest.mark.parametrize("width", [1440, 768, 390])
def test_inline_edit_new_note_and_five_mb_attachments_across_viewports(width):
    html = render(query={"tab": "manage"}, task_overrides={"visibility": "shared", "has_notes": True})
    note_id = str(uuid4())
    att_id = str(uuid4())
    new_id = str(uuid4())
    initial = {
        "id": note_id,
        "team": True,
        "own": True,
        "can_change": True,
        "can_reply": True,
        "created_at": "сегодня, 15:42",
        "body": "Первое сообщение",
        "edit_version": "",
        "attachments": [
            {
                "id": att_id,
                "filename": "report.pdf",
                "content_type": "application/pdf",
                "size_bytes": 1024 * 512,
                "url": f"/web/tasks/135/notes/{note_id}/attachments/{att_id}",
            }
        ],
    }
    posts = []
    patches = []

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
            route.fulfill(json={"items": [initial], "older": None, "focus": None})
        elif url.path.endswith("/notes") and req.method == "POST":
            posts.append(req.post_data_buffer)
            created = {
                "id": new_id,
                "team": False,
                "own": True,
                "can_change": True,
                "can_reply": True,
                "created_at": "сегодня, 15:45",
                "body": "Новая из сайдбара",
                "edit_version": "",
                "attachments": [
                    {
                        "id": str(uuid4()),
                        "filename": "brief.txt",
                        "content_type": "text/plain",
                        "size_bytes": 12,
                        "url": f"/web/tasks/135/notes/{new_id}/attachments/1",
                    }
                ],
            }
            route.fulfill(json={"items": [initial, created], "older": None, "focus": new_id})
        elif url.path.endswith(note_id) and req.method == "PATCH":
            patches.append(req.post_data_buffer)
            initial["body"] = "Исправлено инлайн"
            initial["edited"] = True
            initial["attachments"] = []
            route.fulfill(json={"items": [initial], "older": None, "focus": note_id})
        else:
            route.fulfill(status=404)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": width, "height": 844}, reduced_motion="reduce")
        page.set_default_timeout(5000)
        page.route("**/*", serve)
        page.goto("http://task.test/web/tasks/135?tab=manage")
        panel = page.locator("[data-notes-panel]")
        page.locator("[data-notes-open]").click()
        expect(panel).to_be_visible()
        first_note = panel.locator("article").first
        expect(first_note.locator(".task-note-tile")).to_have_count(1)
        expect(first_note.locator(".task-note-tile-ext")).to_have_text("PDF")
        expect(first_note.locator(".task-note-tile-remove")).to_be_visible()

        # Inline editing happens inside the message article itself.
        first_note.locator("[data-note-edit]").click()
        expect(first_note).to_have_class("task-note is-editing")
        expect(first_note.locator("[data-note-editor]")).to_be_visible()
        # Removing existing attachment + trying an oversized >5MB file triggers 5 MB error.
        first_note.locator("[data-note-editor-files]").set_input_files(
            {"name": "huge.bin", "mimeType": "application/octet-stream", "buffer": b"x" * (5 * 1024 * 1024 + 1)}
        )
        expect(first_note.locator("[data-note-editor-error]")).to_contain_text("5 МБ")
        first_note.locator("[data-note-editor] .task-note-tile-remove").first.click()
        first_note.locator("[data-note-editor-body]").fill("Исправлено инлайн")
        first_note.locator("[data-note-editor-submit]").click()
        expect(first_note.locator(".task-note-body")).to_have_text("Исправлено инлайн")
        assert patches and att_id.encode() in patches[0]

        # "Новая заметка" button below the thread opens composer and uploads valid attachment.
        panel.locator("[data-note-new]").click()
        editor = panel.locator("[data-note-editor]")
        expect(editor).to_be_visible()
        editor.locator("[data-note-editor-body]").fill("Новая из сайдбара")
        editor.locator("[data-note-editor-files]").set_input_files(
            {"name": "brief.txt", "mimeType": "text/plain", "buffer": b"hello world!"}
        )
        expect(editor.locator("[data-note-editor-picked] .task-note-tile-ext")).to_have_text("TXT")
        editor.locator("[data-note-editor-submit]").click()
        expect(panel.locator("article")).to_have_count(2)
        expect(panel.locator("article").last.locator(".task-note-tile-ext")).to_have_text("TXT")
        # Own private note has no Reply button.
        expect(panel.locator("article").last.locator("[data-note-reply]")).to_be_hidden()
        assert posts and b"brief.txt" in posts[0]
        assert panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1")

        # Clipboard paste of screenshot + Finder-copied PDF on main note composer + spacing & divider check.
        if width <= 820:
            page.keyboard.press("Escape")
        note_textarea = page.locator('[data-note-form] textarea[name="body"]')
        note_textarea.evaluate(
            """el => {
            const dt = new DataTransfer();
            const pngBytes = new Uint8Array([137,80,78,71,13,10,26,10]);
            dt.items.add(new File([pngBytes], 'image.png', { type: 'image/png' }));
            el.dispatchEvent(new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: dt }));

            const dtFinder = new DataTransfer();
            dtFinder.setData('text/plain', 'contract.pdf');
            dtFinder.items.add(new File(['%PDF-1.4 test'], 'contract.pdf', { type: 'application/pdf' }));
            el.dispatchEvent(new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: dtFinder }));
        }"""
        )
        expect(note_textarea).to_have_value("")
        form_files = page.locator("[data-note-form-files]")
        expect(form_files).to_be_visible()
        expect(form_files.locator(".task-note-tile")).to_have_count(2)
        expect(form_files.locator(".task-note-tile-thumb")).to_have_count(1)
        expect(form_files.locator(".task-note-tile-ext")).to_have_text("PDF")
        metrics = page.locator("[data-note-form] .task-note-composer").evaluate(
            """composer => {
            const filesEl = composer.querySelector('[data-note-form-files]');
            const tile = filesEl.querySelector('.task-note-tile');
            const cRect = composer.getBoundingClientRect();
            const tRect = tile.getBoundingClientRect();
            return {
                insetLeft: tRect.left - cRect.left,
                insetTop: tRect.top - cRect.top,
                borderBottom: parseFloat(getComputedStyle(filesEl).borderBottomWidth || '0'),
            };
        }"""
        )
        assert metrics["insetLeft"] >= 10 and metrics["insetTop"] >= 10
        assert metrics["borderBottom"] >= 1
        browser.close()
