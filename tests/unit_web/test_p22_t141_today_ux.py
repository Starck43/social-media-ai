"""P22-T141: Today dashboard, workspace switcher, session continuity, and right-drawer UX contracts."""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from starlette.responses import RedirectResponse

from app.services.workspace.today_agenda import describe, pack_agenda
from app.web.workspace_preference import COOKIE, cookie_matches, preferred_workspace, remember_workspace
from tests.unit_web.test_p20_t07_today_home import _render_dashboard
from tests.unit_web.test_p22_t41_task_edit_ux import _common_ctx, _templates
from tests.unit_web.test_p22_t132_agenda import NOW, task

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


# ── AC 1: Cross-workspace fresh results grouping & no duplicate buttons ─────


def test_fresh_results_grouped_by_workspace_without_duplicate_buttons():
    snapshot = {
        "workspace_id": 1,
        "user_id": 10,
        "scope": "mine",
        "include_dismissed": False,
        "by_key": {
            "brief": {"status": "ok", "brief": {"status": "ok", "time_label": "12:04", "warnings": []}},
            "today_plan": {"status": "ok", "items": [], "hidden_count": 0, "meta": {"agenda": {}}},
            "needs_action": {"status": "ok", "meta": {}},
            "awaiting_reply": {"title": "Ждут ответа", "status": "ok", "items": []},
            "decisions": {"title": "Ждут решения", "status": "ok", "items": []},
            "attention": {"status": "ok", "items": []},
        },
    }
    html = _render_dashboard(
        snapshot,
        start_here_only=True,
        open_task_create=True,
        can_open_chat=True,
        personal_feed={
            "status": "ok",
            "window_label": "Завершены за последние 24 часа",
            "has_older": False,
            "items": [
                {
                    "workspace_id": 2,
                    "workspace_label": "work",
                    "task_id": 2,
                    "title": "Сбор публикаций Анны Стрижовой",
                    "origin_label": "Ручной запуск",
                    "run_id": 36,
                    "finished_at": NOW,
                    "href": None,
                },
                {
                    "workspace_id": 2,
                    "workspace_label": "work",
                    "task_id": 9,
                    "title": "Мониторинг упоминаний бренда",
                    "origin_label": "По расписанию",
                    "run_id": 37,
                    "finished_at": NOW,
                    "href": None,
                },
            ],
        },
        other_priority={"items": []},
    )
    dom = BeautifulSoup(html, "html.parser")
    groups = dom.select("[data-fresh-workspace-group]")
    assert len(groups) == 1
    assert groups[0]["data-fresh-workspace-group"] == "2"

    # Single workspace transition button for the entire "work" group, never repeated per task row.
    ws_switches = groups[0].select('form[action="/workspaces/select"] button.today-results-ws-switch')
    assert len(ws_switches) == 1
    assert "Перейти в «work»" in ws_switches[0].get_text(strip=True)
    assert "Все результаты задачи" not in groups[0].get_text()

    # "Просмотрено" button removed completely; task titles themselves open the result.
    assert "Просмотрено" not in dom.get_text()
    assert not dom.select('form[action*="/seen"]')
    open_forms = groups[0].select("form.today-result-open-form")
    assert [f["action"] for f in open_forms] == [
        "/web/today/tasks/2/2/open",
        "/web/today/tasks/2/9/open",
    ]
    assert "·  ·" not in groups[0].get_text()


def test_fresh_result_modal_only_acknowledges_verified_run_and_surfaces_failures():
    import os

    from playwright.sync_api import expect, sync_playwright

    snapshot = {
        "workspace_id": 7,
        "user_id": 10,
        "scope": "mine",
        "include_dismissed": False,
        "by_key": {
            "brief": {"status": "ok", "brief": {"status": "ok", "time_label": "12:04", "warnings": []}},
            "today_plan": {"status": "ok", "items": [], "hidden_count": 0, "meta": {"agenda": {}}},
            "needs_action": {"status": "ok", "meta": {}},
            "awaiting_reply": {"title": "Ждут ответа", "status": "ok", "items": []},
            "decisions": {"title": "Ждут решения", "status": "ok", "items": []},
            "attention": {"status": "ok", "items": []},
        },
    }
    raw_html = _render_dashboard(
        snapshot,
        personal_feed={
            "status": "ok",
            "window_label": "Завершены за последние 24 часа",
            "has_older": False,
            "items": [
                {
                    "workspace_id": 7,
                    "workspace_label": "Workspace 7",
                    "task_id": 21,
                    "title": "Первый результат",
                    "origin_label": "Ручной запуск",
                    "run_id": 501,
                    "finished_at": NOW,
                    "href": "/web/tasks/21/results",
                },
                {
                    "workspace_id": 7,
                    "workspace_label": "Workspace 7",
                    "task_id": 21,
                    "title": "Второй результат",
                    "origin_label": "Ручной запуск",
                    "run_id": 502,
                    "finished_at": NOW,
                    "href": "/web/tasks/21/results",
                },
            ],
        },
    )
    doc = raw_html.replace(
        "<html>",
        '<html lang="ru"><head><meta name="viewport" content="width=device-width,initial-scale=1">'
        + "".join(
            f'<script defer src="/static/js/{asset}.js"></script>'
            for asset in ("shell", "today-actions", "task-results-modal", "task-editor-dialog")
        )
        + "</head>",
    )
    assert 'data-task-results-run-id="501"' in doc
    assert 'href="/web/tasks/21/results?run_id=501"' in doc
    assert 'data-task-results-workspace-id="7"' in doc
    assert 'data-task-results-csrf="csrf-token-123"' in doc
    doc = doc.replace(
        'class="today-row-title today-result-title today-result-title-link"',
        'class="today-row-title today-result-title today-result-title-link" data-task-edit-href="/web/tasks/21?edit=1#task-editor-summary"',
    )

    snippet = """<div class="task-results-view" data-task-results-view data-results-mode="analysis"
        data-results-task-id="21" data-results-task-title="#21: Fresh" data-results-card-href="/web/tasks/21"
        data-results-selected-run="__RUN__" data-results-ack-url="/web/today/results/7/__RUN__/seen"
        data-results-ack-task="21" data-results-ack-csrf="csrf-token-123">Результат</div>"""

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        for mode in ("success", "load_fail", "mismatch", "ack_fail", "retry_success"):
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            posts, gets = [], []

            def make_serve(scenario):
                def serve(route, request=None):
                    url = urlsplit(route.request.url)
                    if url.netloc != "today.invalid":
                        return route.abort()
                    if url.path.startswith("/static/"):
                        asset = ROOT / "app" / url.path.lstrip("/")
                        return route.fulfill(path=str(asset)) if asset.is_file() else route.fulfill(status=404)
                    if url.path == "/web/tasks/21/results":
                        gets.append(url)
                        if scenario == "load_fail" or (scenario == "retry_success" and len(gets) == 1):
                            return route.fulfill(status=500, body="error")
                        run_id = parse_qs(url.query).get("run_id", [""])[0]
                        selected = "999" if scenario == "mismatch" else run_id
                        return route.fulfill(
                            content_type="text/html; charset=utf-8",
                            body=snippet.replace("__RUN__", selected or "999"),
                        )
                    if url.path.startswith("/web/today/results/7/") and url.path.endswith("/seen"):
                        posts.append((url.path, route.request.post_data or ""))
                        if scenario == "ack_fail":
                            return route.fulfill(status=503, json={"ok": False, "error": "storage_unavailable"})
                        return route.fulfill(json={"ok": True, "run_id": 501, "task_id": 21})
                    if url.path == "/web/":
                        return route.fulfill(content_type="text/html; charset=utf-8", body=doc)
                    return route.fulfill(content_type="text/html; charset=utf-8", body=doc)

                return serve

            page.route("**/*", make_serve(mode))
            page.goto("https://today.invalid/web/")
            row = page.locator('[data-fresh-run="501"]')
            other_row = page.locator('[data-fresh-run="502"]')
            expect(row).to_be_visible()
            row.get_by_role("link", name="Первый результат").click()
            modal = page.locator("#task-results-modal")
            expect(modal).to_be_visible()
            if mode == "success":
                expect(modal.locator("[data-task-results-view]")).to_be_visible()
                expect(row).to_have_count(0)
                expect(other_row).to_be_visible()
                assert gets and parse_qs(gets[-1].query) == {"partial": ["1"], "run_id": ["501"]}
                assert len(posts) == 1 and posts[0][0] == "/web/today/results/7/501/seen"
                assert "_csrf=csrf-token-123" in posts[0][1] and "task_id=21" in posts[0][1]
                expect(modal.locator("[data-results-modal-edit]")).to_be_hidden()
            elif mode == "load_fail":
                expect(modal.locator(".task-results-error")).to_contain_text("Не удалось загрузить результаты задачи")
                expect(modal.locator("[data-results-modal-edit]")).to_be_hidden()
                expect(modal.locator("[data-results-modal-card]")).to_have_attribute("href", "/web/tasks/21")
                expect(modal.locator(".task-results-error a")).to_have_attribute(
                    "href", "/web/tasks/21/results?run_id=501"
                )
                expect(row).to_have_count(1)
                assert posts == []
            elif mode == "mismatch":
                expect(modal.locator(".task-results-error")).to_contain_text(
                    "Не удалось подтвердить выбранный запуск задачи"
                )
                expect(modal.locator("[data-results-modal-edit]")).to_be_hidden()
                expect(modal.locator("[data-results-modal-card]")).to_have_attribute("href", "/web/tasks/21")
                expect(modal.locator(".task-results-error a")).to_have_attribute(
                    "href", "/web/tasks/21/results?run_id=501"
                )
                expect(row).to_have_count(1)
                assert posts == []
            elif mode == "retry_success":
                expect(modal.locator(".task-results-error")).to_contain_text("Не удалось загрузить результаты задачи")
                expect(row).to_have_count(1)
                assert posts == []
                page.keyboard.press("Escape")
                expect(modal).not_to_be_visible()
                row.get_by_role("link", name="Первый результат").click()
                expect(modal.locator("[data-task-results-view]")).to_be_visible()
                expect(modal.locator(".task-results-error")).to_have_count(0)
                expect(modal.locator("[data-results-ack-error]")).to_have_count(0)
                expect(row).to_have_count(0)
                assert len(posts) == 1
            else:
                expect(modal.locator("[data-task-results-view]")).to_be_visible()
                expect(modal.locator("[data-results-ack-error]")).to_contain_text("не отмечен просмотренным")
                expect(row).to_have_count(1)
                assert len(posts) == 1
            page.close()
        browser.close()


def test_modal_task_switch_error_keeps_new_task_header_and_selected_fallback():
    from playwright.sync_api import expect, sync_playwright

    snapshot = {
        "workspace_id": 7,
        "user_id": 10,
        "scope": "mine",
        "include_dismissed": False,
        "by_key": {
            "brief": {"status": "ok", "brief": {"status": "ok", "time_label": "12:04", "warnings": []}},
            "today_plan": {"status": "ok", "items": [], "hidden_count": 0, "meta": {"agenda": {}}},
            "needs_action": {"status": "ok", "meta": {}},
            "awaiting_reply": {"title": "Ждут ответа", "status": "ok", "items": []},
            "decisions": {"title": "Ждут решения", "status": "ok", "items": []},
            "attention": {"status": "ok", "items": []},
        },
    }
    raw_html = _render_dashboard(
        snapshot,
        personal_feed={
            "status": "ok",
            "window_label": "Завершены за последние 24 часа",
            "has_older": False,
            "items": [
                {
                    "workspace_id": 7,
                    "workspace_label": "Workspace 7",
                    "task_id": 21,
                    "title": "Первый результат",
                    "origin_label": "Ручной запуск",
                    "run_id": 501,
                    "finished_at": NOW,
                    "href": "/web/tasks/21/results",
                },
                {
                    "workspace_id": 7,
                    "workspace_label": "Workspace 7",
                    "task_id": 22,
                    "title": "Второй результат",
                    "origin_label": "Ручной запуск",
                    "run_id": 502,
                    "finished_at": NOW,
                    "href": "/web/tasks/22/results",
                },
            ],
        },
    )
    doc = raw_html.replace(
        "<html>",
        '<html lang="ru"><head><meta name="viewport" content="width=device-width,initial-scale=1">'
        + "".join(
            f'<script defer src="/static/js/{asset}.js"></script>'
            for asset in ("shell", "today-actions", "task-results-modal", "task-editor-dialog")
        )
        + "</head>",
    )
    snippet_a = (
        '<div class="task-results-view" data-task-results-view data-results-task-id="21" '
        'data-results-task-title="#21: A editable" data-results-card-href="/web/tasks/21" '
        'data-results-edit-href="/web/tasks/21?edit=1" data-results-selected-run="501" '
        'data-results-ack-url="/web/today/results/7/501/seen" data-results-ack-task="21" '
        'data-results-ack-csrf="csrf-token-123">Только результат A</div>'
    )
    snippet_b_mismatch = (
        '<div class="task-results-view" data-task-results-view data-results-task-id="22" '
        'data-results-task-title="#22: B mismatch" data-results-card-href="/web/tasks/22" '
        'data-results-edit-href="/web/tasks/22?edit=1" data-results-selected-run="999" '
        'data-results-ack-url="/web/today/results/7/999/seen" data-results-ack-task="22" '
        'data-results-ack-csrf="csrf-token-123">Чужой результат</div>'
    )
    snippet_b_correct = (
        '<div class="task-results-view" data-task-results-view data-results-task-id="22" '
        'data-results-task-title="#22: B editable" data-results-card-href="/web/tasks/22" '
        'data-results-edit-href="/web/tasks/22?edit=1" data-results-selected-run="502" '
        'data-results-ack-url="/web/today/results/7/502/seen" data-results-ack-task="22" '
        'data-results-ack-csrf="csrf-token-123">Только результат B</div>'
    )
    fallback_page = (
        '<!doctype html><html><head><script defer src="/static/js/task-results-modal.js"></script></head>'
        f"<body>{snippet_b_correct}</body></html>"
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        for mode in ("load_fail", "mismatch"):
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            posts = []

            def serve(route):
                url = urlsplit(route.request.url)
                if url.netloc != "today.invalid":
                    return route.abort()
                if url.path.startswith("/static/"):
                    asset = ROOT / "app" / url.path.lstrip("/")
                    return route.fulfill(path=str(asset)) if asset.is_file() else route.fulfill(status=404)
                if url.path == "/web/tasks/21/results":
                    return route.fulfill(content_type="text/html; charset=utf-8", body=snippet_a)
                if url.path == "/web/tasks/22/results":
                    if parse_qs(url.query).get("partial") == ["1"]:
                        if mode == "load_fail":
                            return route.fulfill(status=500, body="error")
                        return route.fulfill(content_type="text/html; charset=utf-8", body=snippet_b_mismatch)
                    return route.fulfill(content_type="text/html; charset=utf-8", body=fallback_page)
                if url.path.startswith("/web/today/results/7/") and url.path.endswith("/seen"):
                    posts.append((url.path, route.request.post_data or ""))
                    return route.fulfill(json={"ok": True})
                return route.fulfill(content_type="text/html; charset=utf-8", body=doc)

            page.route("**/*", serve)
            page.goto("https://today.invalid/web/")
            modal = page.locator("#task-results-modal")
            row_a = page.locator('[data-fresh-run="501"]')
            row_b = page.locator('[data-fresh-run="502"]')
            row_a.get_by_role("link").click()
            expect(modal.locator("[data-task-results-view]")).to_contain_text("Только результат A")
            expect(modal.locator("[data-results-modal-edit]")).to_be_visible()
            expect(modal.locator("[data-results-modal-edit]")).to_have_attribute("href", "/web/tasks/21?edit=1")
            page.keyboard.press("Escape")
            expect(modal).not_to_be_visible()
            row_b.get_by_role("link").click()
            expect(modal).to_be_visible()
            expect(modal.locator(".task-results-error")).to_be_visible()
            expect(modal.locator("[data-task-results-modal-title]")).to_have_text("Второй результат")
            expect(modal.locator("[data-results-modal-edit]")).to_be_hidden()
            expect(modal.locator("[data-results-modal-card]")).to_have_attribute("href", "/web/tasks/22")
            fallback = modal.locator(".task-results-error a")
            expect(fallback).to_have_attribute("href", "/web/tasks/22/results?run_id=502")
            assert [path for path, _ in posts] == ["/web/today/results/7/501/seen"]
            fallback.click()
            page.wait_for_url("**/web/tasks/22/results?run_id=502")
            expect(page.locator("[data-task-results-view]")).to_contain_text("Только результат B")
            expect(page.locator("[data-task-results-view]")).not_to_contain_text("Только результат A")
            expect(page.locator("[data-task-results-view]")).to_have_attribute("data-results-ack-state", "done")
            assert [path for path, _ in posts] == [
                "/web/today/results/7/501/seen",
                "/web/today/results/7/502/seen",
            ]
            assert "task_id=22" in posts[-1][1]
            page.close()
        browser.close()


def test_last_visible_acknowledgement_uses_bounded_refresh_message_and_counts():
    from playwright.sync_api import expect, sync_playwright

    snapshot = {
        "workspace_id": 7,
        "user_id": 10,
        "scope": "mine",
        "include_dismissed": False,
        "by_key": {
            "brief": {"status": "ok", "brief": {"status": "ok", "time_label": "12:04", "warnings": []}},
            "today_plan": {"status": "ok", "items": [], "hidden_count": 0, "meta": {"agenda": {}}},
            "needs_action": {"status": "ok", "meta": {}},
            "awaiting_reply": {"title": "Ждут ответа", "status": "ok", "items": []},
            "decisions": {"title": "Ждут решения", "status": "ok", "items": []},
            "attention": {"status": "ok", "items": []},
        },
    }

    def render_with(feed):
        raw = _render_dashboard(snapshot, personal_feed=feed)
        return raw.replace(
            "<html>",
            '<html lang="ru"><head><meta name="viewport" content="width=device-width,initial-scale=1">'
            + "".join(
                f'<script defer src="/static/js/{asset}.js"></script>'
                for asset in ("shell", "today-actions", "task-results-modal", "task-editor-dialog")
            )
            + "</head>",
        )

    def snippet(task_id, run_id, text):
        return (
            f'<div class="task-results-view" data-task-results-view data-results-task-id="{task_id}" '
            f'data-results-task-title="#{task_id}: {text}" data-results-card-href="/web/tasks/{task_id}" '
            f'data-results-selected-run="{run_id}" data-results-ack-url="/web/today/results/7/{run_id}/seen" '
            f'data-results-ack-task="{task_id}" data-results-ack-csrf="csrf-token-123">{text}</div>'
        )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        for mode in ("two_groups", "partial"):
            if mode == "two_groups":
                doc = render_with(
                    {
                        "status": "ok",
                        "window_label": "Завершены за последние 24 часа",
                        "has_older": False,
                        "items": [
                            {
                                "workspace_id": 7,
                                "workspace_label": "Workspace 7",
                                "task_id": 21,
                                "title": "Первый результат",
                                "origin_label": "Ручной запуск",
                                "run_id": 501,
                                "finished_at": NOW,
                                "href": "/web/tasks/21/results",
                            },
                            {
                                "workspace_id": 8,
                                "workspace_label": "Workspace 8",
                                "task_id": 22,
                                "title": "Второй результат",
                                "origin_label": "Ручной запуск",
                                "run_id": 502,
                                "finished_at": NOW,
                                "href": "/web/tasks/22/results",
                            },
                        ],
                    }
                )
                row_ids = [501, 502]
            else:
                doc = render_with(
                    {
                        "status": "partial",
                        "window_label": "Завершены за последние 24 часа",
                        "has_older": False,
                        "items": [
                            {
                                "workspace_id": 7,
                                "workspace_label": "Workspace 7",
                                "task_id": 23,
                                "title": "Последний видимый результат",
                                "origin_label": "Ручной запуск",
                                "run_id": 601,
                                "finished_at": NOW,
                                "href": "/web/tasks/23/results",
                            }
                        ],
                    }
                )
                row_ids = [601]
            page = browser.new_page(viewport={"width": 1280, "height": 800})

            def serve(route):
                url = urlsplit(route.request.url)
                if url.netloc != "today.invalid":
                    return route.abort()
                if url.path.startswith("/static/"):
                    asset = ROOT / "app" / url.path.lstrip("/")
                    return route.fulfill(path=str(asset)) if asset.is_file() else route.fulfill(status=404)
                if url.path.startswith("/web/tasks/") and url.path.endswith("/results"):
                    query = parse_qs(url.query)
                    task_id = int(url.path.split("/")[3])
                    run_id = int(query.get("run_id", ["0"])[0])
                    return route.fulfill(
                        content_type="text/html; charset=utf-8",
                        body=snippet(task_id, run_id, f"Result {run_id}"),
                    )
                if url.path.startswith("/web/today/results/7/") and url.path.endswith("/seen"):
                    return route.fulfill(json={"ok": True})
                return route.fulfill(content_type="text/html; charset=utf-8", body=doc)

            page.route("**/*", serve)
            page.goto("https://today.invalid/web/")
            modal = page.locator("#task-results-modal")
            for index, run_id in enumerate(row_ids):
                row = page.locator(f'[data-fresh-run="{run_id}"]')
                expect(row).to_be_visible()
                row.get_by_role("link").click()
                expect(modal.locator("[data-task-results-view]")).to_contain_text(f"Result {run_id}")
                expect(row).to_have_count(0)
                page.keyboard.press("Escape")
                expect(modal).not_to_be_visible()
                feed = page.locator(".today-fresh-results")
                if index == 0 and mode == "two_groups":
                    assert feed.locator(".today-results-ws-group").count() == 1
                    assert feed.locator(".today-results-ws-group .today-count").inner_text() == "1"
                    assert feed.locator(".today-results-title-wrap .today-count").inner_text() == "1"
                    assert feed.locator("[data-fresh-visible-done]").count() == 0
            feed = page.locator(".today-fresh-results")
            assert feed.locator(".today-results-ws-group").count() == 0
            assert feed.locator(".today-results-title-wrap .today-count").count() == 0
            done = feed.locator("[data-fresh-visible-done]")
            expect(done).to_be_visible()
            expect(done).to_contain_text("Видимые новые результаты просмотрены")
            expect(done).not_to_contain_text("новых непросмотренных результатов нет")
            expect(done.locator("[data-fresh-refresh]")).to_have_attribute("href", "/web/")
            if mode == "partial":
                expect(page.locator(".today-fresh-results")).to_contain_text(
                    "Часть результатов сейчас нельзя проверить."
                )
            else:
                assert "новых непросмотренных результатов нет" not in page.content()
            page.close()
        browser.close()


def test_modal_refresh_preserves_selected_run_and_keeps_task_wide_browsing():
    from playwright.sync_api import expect, sync_playwright

    snapshot = {
        "workspace_id": 7,
        "user_id": 10,
        "scope": "mine",
        "include_dismissed": False,
        "by_key": {
            "brief": {"status": "ok", "brief": {"status": "ok", "time_label": "12:04", "warnings": []}},
            "today_plan": {"status": "ok", "items": [], "hidden_count": 0, "meta": {"agenda": {}}},
            "needs_action": {"status": "ok", "meta": {}},
            "awaiting_reply": {"title": "Ждут ответа", "status": "ok", "items": []},
            "decisions": {"title": "Ждут решения", "status": "ok", "items": []},
            "attention": {"status": "ok", "items": []},
        },
    }
    raw_html = _render_dashboard(
        snapshot,
        personal_feed={
            "status": "ok",
            "window_label": "Завершены за последние 24 часа",
            "has_older": False,
            "items": [
                {
                    "workspace_id": 7,
                    "workspace_label": "Workspace 7",
                    "task_id": 21,
                    "title": "Результат для обновления",
                    "origin_label": "Ручной запуск",
                    "run_id": 501,
                    "finished_at": NOW,
                    "href": "/web/tasks/21/results",
                }
            ],
        },
    )
    doc = raw_html.replace(
        "<html>",
        '<html lang="ru"><head><meta name="viewport" content="width=device-width,initial-scale=1">'
        + "".join(
            f'<script defer src="/static/js/{asset}.js"></script>'
            for asset in ("shell", "today-actions", "task-results-modal", "task-editor-dialog")
        )
        + "</head>",
    )
    doc = doc.replace(
        "</html>",
        '<a id="wide-opener" data-task-results-open="/web/tasks/21/results" '
        'data-task-results-title="Все результаты">Все результаты</a></html>',
    )

    def snippet(selected):
        attrs = (
            ' data-results-selected-run="501" data-results-ack-url="/web/today/results/7/501/seen" '
            'data-results-ack-task="21" data-results-ack-csrf="csrf-token-123"'
            if selected
            else ""
        )
        return (
            f'<div class="task-results-view" data-task-results-view data-results-mode="analysis" '
            f'data-results-task-id="21" data-results-task-title="#21: Fresh" '
            f'data-results-card-href="/web/tasks/21"{attrs}>'
            '<form data-task-digest-toggle action="/web/tasks/21/digest-toggle" method="post">'
            '<input type="hidden" name="_csrf" value="csrf-token-123">'
            '<button type="submit">Рассылка</button></form>'
            '<form data-task-results-delete action="/web/tasks/21/results/delete" method="post">'
            '<input type="hidden" name="_csrf" value="csrf-token-123">'
            '<button type="submit">Удалить</button></form>'
            "</div>"
        )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        for mode in ("selected", "wide"):
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            gets = []

            def serve(route):
                url = urlsplit(route.request.url)
                if url.netloc != "today.invalid":
                    return route.abort()
                if url.path.startswith("/static/"):
                    asset = ROOT / "app" / url.path.lstrip("/")
                    return route.fulfill(path=str(asset)) if asset.is_file() else route.fulfill(status=404)
                if url.path == "/web/tasks/21/results" and route.request.method == "GET":
                    gets.append(parse_qs(url.query))
                    return route.fulfill(content_type="text/html; charset=utf-8", body=snippet(mode == "selected"))
                if url.path in {"/web/tasks/21/digest-toggle", "/web/tasks/21/results/delete"}:
                    return route.fulfill(json={"ok": True})
                if url.path == "/web/today/results/7/501/seen":
                    return route.fulfill(json={"ok": True, "run_id": 501, "task_id": 21})
                return route.fulfill(content_type="text/html; charset=utf-8", body=doc)

            page.route("**/*", serve)
            page.goto("https://today.invalid/web/")
            expect(page.locator('[data-fresh-run="501"]')).to_be_visible()
            modal = page.locator("#task-results-modal")
            if mode == "selected":
                page.locator('[data-fresh-run="501"]').get_by_role("link").click()
                expect(modal.locator("[data-task-results-view]")).to_be_visible()
                with page.expect_response(
                    lambda r: r.request.method == "GET" and urlsplit(r.url).path == "/web/tasks/21/results"
                ):
                    modal.get_by_role("button", name="Рассылка").click()
                assert gets[-1] == {"partial": ["1"], "run_id": ["501"]}
                with page.expect_response(
                    lambda r: r.request.method == "GET" and urlsplit(r.url).path == "/web/tasks/21/results"
                ):
                    modal.get_by_role("button", name="Удалить").click()
                assert gets[-1] == {"partial": ["1"], "run_id": ["501"]}
            else:
                page.locator("#wide-opener").click()
                expect(modal.locator("[data-task-results-view]")).to_be_visible()
                with page.expect_response(
                    lambda r: r.request.method == "GET" and urlsplit(r.url).path == "/web/tasks/21/results"
                ):
                    modal.get_by_role("button", name="Удалить").click()
                assert gets[-1] == {"partial": ["1"]}
            page.close()
        browser.close()


# ── AC 2: "С чего начать" agent drawer & task-type source connection panel ──


def test_onboarding_start_here_replaces_connect_source_with_agent_drawer_and_task_type_sources():
    snapshot = {"workspace_id": 5, "user_id": 10, "scope": "mine", "include_dismissed": False, "by_key": {}}
    html = _render_dashboard(
        snapshot,
        start_here_only=True,
        open_task_create=True,
        can_open_chat=True,
        personal_feed={"status": "ok", "items": [], "has_older": False},
        other_priority={"items": []},
    )
    dom = BeautifulSoup(html, "html.parser")
    onboarding = dom.select_one("[data-today-onboarding-only]")
    assert onboarding is not None
    assert "Подключить источник" not in onboarding.get_text()
    assert onboarding.select_one('a[href="/web/sources"]') is None

    create_cta = onboarding.select_one('a[href="/web/tasks/new"][data-unified-task-editor]')
    assert create_cta is not None and "Создать задачу" in create_cta.get_text(strip=True)

    agent_btn = onboarding.select_one("button[data-ask-agent-trigger]")
    assert agent_btn is not None
    assert agent_btn.get_text(strip=True) == "Поручить агенту"
    assert agent_btn["data-context-title"] == "Новая задача"
    assert agent_btn.get("data-page-context") == "new_task"
    assert not agent_btn.get("data-context-id")
    assert not agent_btn.get("data-context-type")
    import json

    suggestions = json.loads(agent_btn["data-context-suggestions"])
    assert any(item.get("label") == "Мониторинг соцсетей" for item in suggestions)
    assert dom.select_one("[data-unified-editor-dialog]") is not None

    # Source controls follow the selected task type. Keep the existing connections visible there.
    ctx = _common_ctx()
    ctx["request"] = NS(query_params={})
    editor_html = (
        _templates()
        .get_template("web/task_quick_create.html")
        .render(
            **ctx,
            embedded_editor=False,
            form_values={},
            automation={
                "platforms": {"vk": "ВКонтакте", "telegram": "Telegram"},
                "sources": [{"id": 1, "name": "Группа ВК", "platform": "vk", "platform_label": "ВКонтакте"}],
                "scenarios": [],
                "can_digest": False,
                "can_create_scenario": False,
            },
            selected_sources=set(),
            context=None,
            members=[],
            current_actor_id=8,
            can_assist=True,
            timezone_name="Europe/Moscow",
            origin=None,
            origin_id=None,
            boundary="cloud",
            thread_id=None,
        )
    )
    editor_dom = BeautifulSoup(editor_html, "html.parser")
    assert not editor_dom.select('[data-task-step="type"] [data-dialog-open], #context-panel [data-source-connect]')
    platform = editor_dom.select_one('[data-task-step="platform"]')
    assert platform.select_one('[data-source-connect="vk"]')["data-dialog-open"] == "source-connect-dialog"
    preview = platform.select_one("[data-configured-sources-preview]")
    assert preview is not None and "Группа ВК" in preview.get_text() and "ВКонтакте" in preview.get_text()


@pytest.mark.asyncio
async def test_new_task_page_context_reaches_agent_boundary_without_evidence_resolution():
    from test_p20_t08_chat_workspace import _load_chat_module

    async def forbidden_resolve(*_args):
        raise AssertionError("new-task page context must not be resolved as evidence")

    chat_mod, turns = _load_chat_module(resolve_fn=forbidden_resolve)
    req = NS(
        headers={"x-requested-with": "XMLHttpRequest", "accept": "application/json"},
        state=NS(
            web_user=NS(id=7),
            tenant_id=12,
            memberships=[],
            web_perms=NS(can_open_chat=True),
        ),
        session={},
    )
    response = await chat_mod.chat_send(
        req,
        text="Создай задачу мониторинга отзывов за неделю",
        token="valid-csrf",
        page_context="new_task",
        context_type="",
        context_id="",
        boundary="cloud",
        conversation="main",
    )
    assert response.status_code == 200
    assert len(turns) == 1
    assert "Новая задача" in turns[0]["text"]
    assert "Создай задачу мониторинга отзывов за неделю" in turns[0]["text"]
    assert "evidence_context" not in req.session

    with pytest.raises(Exception) as exc_info:
        await chat_mod.chat_send(
            req,
            text="Неизвестный контекст",
            token="valid-csrf",
            page_context="today",
            context_type="",
            context_id="",
            boundary="cloud",
            conversation="main",
        )
    assert getattr(exc_info.value, "status_code", None) == 400
    assert len(turns) == 1

    # Pending confirmation/cancellation replies stay literal for the runtime confirmation gate.
    async def pending_confirmation(_session_id):
        return True

    original_pending = chat_mod._confirmation_pending
    chat_mod._confirmation_pending = pending_confirmation
    try:
        for reply in ("да", "нет"):
            pending_response = await chat_mod.chat_send(
                req,
                text=reply,
                token="valid-csrf",
                page_context="new_task",
                context_type="",
                context_id="",
                boundary="cloud",
                conversation="main",
            )
            assert pending_response.status_code == 200
            assert turns[-1]["text"] == reply
    finally:
        chat_mod._confirmation_pending = original_pending

    # A previously selected cloud evidence record cannot silently leak into a new-task dock turn.
    req.session = {
        "evidence_context": {
            "context_type": "document",
            "context_id": "9",
            "boundary": "cloud",
            "tenant_id": 12,
        }
    }
    before_turns = len(turns)
    with pytest.raises(Exception) as conflict:
        await chat_mod.chat_send(
            req,
            text="Создай новую задачу",
            token="valid-csrf",
            page_context="new_task",
            context_type="",
            context_id="",
            boundary="cloud",
            conversation="main",
        )
    assert getattr(conflict.value, "status_code", None) == 409
    assert len(turns) == before_turns
    assert req.session["evidence_context"]["context_id"] == "9"

    # An explicitly selected record still resolves and reaches the runtime with its evidence.
    async def allowed_resolve(context_type, context_id, boundary):
        return {
            "id": context_id,
            "context_id": str(context_id),
            "type": context_type,
            "title": "Договор",
            "source_ref": f"document:{context_id}",
            "ref": f"document:{context_id}",
            "citation_anchor": "#1",
            "revision_hash": "sha256:123",
            "excerpt": "Краткая выдержка",
            "data_boundary": boundary,
            "boundary": boundary,
            "is_local_only": False,
        }

    evidence_mod, evidence_turns = _load_chat_module(resolve_fn=allowed_resolve)
    evidence_req = NS(
        headers={"x-requested-with": "XMLHttpRequest", "accept": "application/json"},
        state=NS(
            web_user=NS(id=7),
            tenant_id=12,
            memberships=[],
            web_perms=NS(can_open_chat=True),
        ),
        session={
            "evidence_context": {
                "context_type": "document",
                "context_id": "9",
                "boundary": "cloud",
                "tenant_id": 12,
            }
        },
    )
    evidence_response = await evidence_mod.chat_send(
        evidence_req,
        text="Проверь условия",
        token="valid-csrf",
        context_type="document",
        context_id="9",
        boundary="cloud",
        conversation="main",
    )
    assert evidence_response.status_code == 200
    assert "Договор" in evidence_turns[-1]["text"] and "Краткая выдержка" in evidence_turns[-1]["text"]

    scope_mod, scope_turns = _load_chat_module(resolve_fn=forbidden_resolve)

    async def task_scope(*_args, **_kwargs):
        return NS(
            is_task=True,
            session_id=None,
            task_id=5,
            title="Задача",
            scenario_name="",
            step="",
            kind="task",
            available=True,
            delegation=True,
            reason="",
        )

    scope_mod._scope_for = task_scope
    task_req = NS(
        headers={"x-requested-with": "XMLHttpRequest", "accept": "application/json"},
        state=NS(
            web_user=NS(id=7),
            tenant_id=12,
            memberships=[],
            web_perms=NS(can_open_chat=True),
        ),
        session={},
    )
    with pytest.raises(Exception) as task_conflict:
        await scope_mod.chat_send(
            task_req,
            text="Создай новую задачу",
            token="valid-csrf",
            page_context="new_task",
            context_type="",
            context_id="",
            boundary="cloud",
            conversation="task:5",
        )
    assert getattr(task_conflict.value, "status_code", None) == 409
    assert scope_turns == []

    # An explicit GET handoff clears evidence before rendering the new-task page.
    # POST above still refuses a stale selection, including local-only evidence.
    get_mod, _ = _load_chat_module(resolve_fn=forbidden_resolve)
    get_req = NS(
        headers={},
        state=NS(web_user=None, tenant_id=None, web_perms=NS(can_open_chat=True)),
        session={
            "evidence_context": {
                "context_type": "document",
                "context_id": "9",
                "boundary": "local_only",
                "tenant_id": 12,
            }
        },
    )
    result = await get_mod.chat_page(get_req, page_context="new_task")
    assert result.status_code == 200
    assert result.context["page_context"] == "new_task"
    assert result.context["scoped_context"] is None
    assert "evidence_context" not in get_req.session


def test_full_chat_switch_clears_new_task_page_context():
    import os

    from playwright.sync_api import sync_playwright

    page_html = """<html><body>
    <input type="hidden" name="page_context" value="new_task" data-chat-page-context>
    <script>
      window.__chatPageContext = 'new_task';
      window.__chatConversation = {value: 'main', kind: 'main', title: 'Основной чат', available: true};
    </script>
    <script src="/static/js/chat.js"></script>
    </body></html>"""

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page()

        def serve(route):
            url = urlsplit(route.request.url)
            if url.netloc != "chat.invalid":
                return route.abort()
            if url.path == "/static/js/chat.js":
                return route.fulfill(path=str(ROOT / "app/static/js/chat.js"))
            if url.path == "/web/chat" and "conversation" in parse_qs(url.query):
                return route.fulfill(
                    json={
                        "conversation": {
                            "value": "task:5",
                            "kind": "task",
                            "task_id": 5,
                            "title": "Задача",
                            "available": True,
                        },
                        "conversation_tabs": [],
                        "messages": [],
                        "awaiting_confirmation": False,
                    }
                )
            return route.fulfill(content_type="text/html; charset=utf-8", body=page_html)

        page.route("**/*", serve)
        page.goto("https://chat.invalid/web/chat?page_context=new_task")
        cleared = page.evaluate(
            """async () => {
                const app = chatApp();
                app.$nextTick = (cb) => cb && cb();
                app.visibleMessages = (items) => items;
                app.stashDraft = () => {};
                app.restoreDraft = () => {};
                app.scrollToBottom = () => {};
                app.onScroll = () => {};
                await app.selectConversation('task:5');
                return [window.__chatPageContext, document.querySelector('[data-chat-page-context]').value, app.conversation.value];
            }"""
        )
        assert cleared == ["", "", "task:5"]
        browser.close()


@pytest.mark.parametrize("width,theme", [(390, "light"), (390, "dark"), (1280, "light"), (1280, "dark")])
def test_onboarding_new_task_dock_preserves_intent_to_agent_request(width, theme):
    import os

    from playwright.sync_api import expect, sync_playwright

    page_template = """{% extends "web/base.html" %}
{% block content %}
<div class="ui-home" data-object-context data-context-type="page" data-context-id="today" data-boundary="cloud">
  <button type="button" data-ask-agent-trigger data-dock-heading="Поручить агенту"
          data-page-context="new_task" data-context-title="Новая задача"
          data-context-summary="Подбор типа задачи, источников и расписания"
          data-context-suggestions='[{"label":"Мониторинг соцсетей","prompt":"Помоги создать задачу мониторинга соцсетей"}]'>Поручить агенту</button>
</div>
{% endblock %}"""
    from tests.shared.settings_layout_fixtures import ROOT as SHARED_ROOT
    from tests.shared.settings_layout_fixtures import context, environment

    ctx = context("member-workspace")
    ctx.update(section="dashboard", request=NS(query_params={}, url=NS(path="/web/")))
    html = environment().from_string(page_template).render(**ctx)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": width, "height": 800}, color_scheme=theme)
        posts = []

        def serve(route):
            url = urlsplit(route.request.url)
            if url.netloc == "fixture.test":
                if url.path == "/web/":
                    return route.fulfill(content_type="text/html; charset=utf-8", body=html)
                if url.path.startswith("/static/"):
                    asset = SHARED_ROOT / "app" / url.path.lstrip("/")
                    return route.fulfill(path=str(asset)) if asset.is_file() else route.fulfill(status=404)
                if url.path == "/web/chat" and route.request.method == "POST":
                    posts.append(route.request.post_data or "")
                    if len(posts) > 1:
                        return route.fulfill(
                            status=409, json={"detail": "Нажмите «Открыть весь чат», чтобы снять контекст."}
                        )
                    return route.fulfill(json={"messages": [{"role": "assistant", "content": "Ответ агента"}]})
            return route.abort()

        page.route("**/*", serve)
        page.goto("http://fixture.test/web/")
        page.locator("[data-ask-agent-trigger]").click()
        drawer = page.locator("#chat-dock-drawer")
        expect(drawer).to_be_visible()
        expect(drawer.locator("[data-dock-chip-title]")).to_have_text("Новая задача")
        suggestion = drawer.get_by_role("button", name="Мониторинг соцсетей")
        suggestion.click()
        composer = drawer.locator("[data-dock-input]")
        expect(composer).to_have_value("Помоги создать задачу мониторинга соцсетей")
        assert posts == []
        composer.fill("Помоги создать задачу: мониторинг отзывов за неделю")
        drawer.locator("[data-dock-send]").click()
        expect(drawer.get_by_text("Ответ агента", exact=True)).to_be_visible()
        assert len(posts) == 1
        body = posts[0]
        assert 'name="page_context"\r\n\r\nnew_task' in body
        assert 'name="context_type"' not in body and 'name="context_id"' not in body
        assert "мониторинг отзывов за неделю" in body
        assert drawer.locator("[data-dock-open-full]").get_attribute("href").find("page_context=new_task") >= 0
        composer.fill("Сохранённый черновик")
        drawer.locator("[data-dock-send]").click()
        expect(drawer.get_by_text("Нажмите «Открыть весь чат», чтобы снять контекст.", exact=True)).to_be_visible()
        expect(composer).to_have_value("Сохранённый черновик")
        browser.close()


def _embedded_editor_markup(*, can_connect=True):
    from app.web.source_catalog import source_service_specs

    ctx = _common_ctx()
    ctx["perms"] = NS(
        can=lambda resource, action: bool(can_connect or (resource == "plannertask" and action == "view")),
        can_manage_workspace=lambda *_a: False,
        is_owner=can_connect,
        workspace_role="owner" if can_connect else "viewer",
        can_open_chat=False,
    )
    ctx["request"] = NS(query_params={"embedded": "1"})
    return (
        _templates()
        .get_template("web/task_quick_create.html")
        .render(
            **ctx,
            embedded_editor=True,
            form_values={},
            connectors=source_service_specs(),
            connector_states={"vk": "add", "telegram": "add"},
            automation={
                "platforms": {"vk": "ВКонтакте", "telegram": "Telegram"},
                "sources": [
                    {
                        "id": 1,
                        "name": "Группа ВК",
                        "platform": "vk",
                    },
                    {
                        "id": 2,
                        "name": "Личный запрос",
                        "platform": "vk",
                        "query_anchor": True,
                    },
                ],
                "scenarios": [],
                "can_digest": False,
                "can_create_scenario": False,
            },
            selected_sources=set(),
            context=None,
            members=[{"id": 8, "username": "starck"}],
            current_actor_id=8,
            can_assist=True,
            timezone_name="Europe/Moscow",
            origin=None,
            origin_id=None,
            boundary="cloud",
            thread_id=None,
        )
    )


def test_read_only_editor_keeps_source_names_without_connection_actions():
    dom = BeautifulSoup(_embedded_editor_markup(can_connect=False), "html.parser")
    assert not dom.select("[data-task-step] [data-source-connect]")
    preview = dom.select_one('[data-task-step="platform"] [data-configured-sources-preview]')
    assert preview is not None
    assert "Группа ВК" in preview.get_text() and "ВКонтакте" in preview.get_text()
    assert "Личный запрос" not in preview.get_text()


@pytest.mark.parametrize("width, theme", [(390, "dark"), (1440, "light")])
def test_embedded_editor_create_type_connect_sources_configured_permissions_and_draft(width, theme):
    import os

    from playwright.sync_api import expect, sync_playwright

    from tests.unit_web.test_p22_t110_source_connections import card

    allowed = _embedded_editor_markup(can_connect=True)
    vk_card = card("vk", "renew")

    from tests.shared.settings_layout_fixtures import ROOT as SHARED_ROOT
    from tests.shared.settings_layout_fixtures import context, environment

    host_template = """{% extends "web/base.html" %}
{% block extra_head %}<script defer src="{{ static_v('js/task-editor-dialog.js') }}"></script>{% endblock %}
{% block content %}
<a class="ui-button" href="/web/tasks/new" data-unified-task-editor data-unified-task-title="Новая задача">Создать задачу</a>
{% include "web/_task_editor_dialog.html" %}
{% endblock %}"""
    host_ctx = context("owner-workspace")
    host_ctx.update(section="dashboard", request=NS(query_params={}, url=NS(path="/web/")))
    host_html = environment().from_string(host_template).render(**host_ctx)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": width, "height": 1000}, color_scheme=theme)
        reads, posts = [], []

        def serve(route):
            url = urlsplit(route.request.url)
            if url.netloc != "fixture.test":
                return route.abort()
            if route.request.method != "GET":
                posts.append(url.path)
                return route.abort()
            if url.path == "/web/":
                return route.fulfill(content_type="text/html; charset=utf-8", body=host_html)
            if url.path == "/web/tasks/new":
                return route.fulfill(content_type="text/html; charset=utf-8", body=allowed)
            if url.path == "/web/settings":
                reads.append(route.request.headers.get("x-source-connect"))
                return route.fulfill(content_type="text/html; charset=utf-8", body=vk_card)
            asset = SHARED_ROOT / "app" / url.path.lstrip("/")
            if url.path.startswith("/static/") and asset.is_file():
                return route.fulfill(path=str(asset))
            return route.abort()

        page.route("**/*", serve)
        page.goto("http://fixture.test/web/")
        page.get_by_role("link", name="Создать задачу").click()
        editor_dialog = page.locator("dialog[data-unified-editor-dialog]")
        expect(editor_dialog).to_be_visible()
        surface = page.frame_locator("dialog[data-unified-editor-dialog] iframe")
        title = surface.locator("#create-title")
        expect(title).to_be_visible()
        title.fill("Черновик новой задачи")
        surface.get_by_role("button", name="Мастер настройки", exact=True).click()
        type_step = surface.locator('[data-task-step="type"]')
        expect(type_step).to_be_visible()
        expect(type_step.locator("[data-dialog-open]")).to_have_count(0)
        type_step.locator('input[value="social"]').check()
        type_step.locator("[data-task-next]").click()
        platform = surface.locator('[data-task-step="platform"]')
        preview = platform.locator("[data-configured-sources-preview]")
        expect(preview).to_be_visible()
        expect(preview).to_contain_text("Группа ВК")
        expect(preview).to_contain_text("ВКонтакте")
        expect(preview).not_to_contain_text("Личный запрос")
        assert reads == []
        connect = platform.locator('[data-source-connect="vk"]')
        connect.press("Enter")
        panel = surface.locator("#source-connect-dialog")
        expect(panel).to_be_visible()
        expect(panel.locator("[data-vk-connect]")).to_be_visible()
        page.keyboard.press("Escape")
        expect(panel).to_be_hidden()
        expect(connect).to_be_focused()
        expect(title).to_have_value("Черновик новой задачи")
        expect(editor_dialog).to_be_visible()
        assert reads == ["vk"] and posts == []
        browser.close()


# ── AC 3 & AC 5: Last workspace persistence across logout/login + 24h CSRF ──


@pytest.mark.asyncio
async def test_last_workspace_survives_logout_relogin_and_csrf_matches_24h_session(monkeypatch):
    import httpx
    from starlette.applications import Starlette
    from starlette.middleware.sessions import SessionMiddleware
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from starlette.staticfiles import StaticFiles

    from app.admin.csrf import CSRFTokenManager, issue_token
    from app.main import create_application
    from app.web import auth as auth_mod
    from app.web.deps import render
    from app.web.middleware import TenantUIMiddleware
    from app.web.workspace_preference import write_workspace_cookie

    # 1. Multi-account cookie preservation & membership revalidation.
    req = NS(session={}, cookies={}, url=NS(scheme="https"), headers={})
    resp1 = remember_workspace(req, RedirectResponse("/"), user_id=10, tenant_id=20)
    req.cookies[COOKIE] = resp1.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
    resp2 = remember_workspace(req, RedirectResponse("/"), user_id=11, tenant_id=30)
    req.cookies[COOKIE] = resp2.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
    req.session.clear()
    assert preferred_workspace(req, 10, [10, 20]) == 20
    assert preferred_workspace(req, 11, [10, 30]) == 30
    assert cookie_matches(req, 10, 20) and cookie_matches(req, 11, 30)
    assert not cookie_matches(req, 10, 10)

    # 2. App CSRF manager lifetime aligns with 24h SessionMiddleware (tokens > 30 min remain valid).
    real_app = create_application()
    assert real_app.state.csrf_manager.expire_seconds == 60 * 60 * 24

    # 3. Middleware cycle with mocked user/membership/auth doubles restores the exact last active workspace,
    # clears stale flashes, revalidates revoked membership, isolates accounts and applies private/no-store.
    users_by_token = {
        "jwt-42": NS(id=42, username="starck", is_active=True, role=None),
        "jwt-43": NS(id=43, username="other", is_active=True, role=None),
    }
    memberships_by_user = {
        42: [
            NS(tenant_id=101, is_active=True, role=NS(codename="owner"), is_owner=True),
            NS(tenant_id=202, is_active=True, role=NS(codename="owner"), is_owner=True),
        ],
        43: [NS(tenant_id=303, is_active=True, role=NS(codename="owner"), is_owner=True)],
    }
    tenants_map = {
        101: NS(id=101, name="test", timezone="Europe/Moscow"),
        202: NS(id=202, name="work", timezone="Europe/Moscow"),
        303: NS(id=303, name="other", timezone="Europe/Moscow"),
    }

    def resolved_user(request):
        return _async_val(users_by_token.get(request.session.get("token")))

    def memberships_for(_self, user_id):
        return _async_val(list(memberships_by_user.get(user_id, [])))

    monkeypatch.setattr(TenantUIMiddleware, "_resolve_user", staticmethod(resolved_user))
    monkeypatch.setattr("app.web.middleware.TenantUserManager.web_memberships", memberships_for)
    monkeypatch.setattr("app.web.middleware.TenantUserManager.member_grants", lambda _self, _m: _async_val(frozenset()))
    monkeypatch.setattr("app.web.middleware.tenants.get", lambda **_kw: _async_val(tenants_map.get(_kw.get("id"))))
    monkeypatch.setattr(auth_mod, "guard_login", lambda *_a: _async_val(None))
    monkeypatch.setattr(auth_mod, "clear_login_failures", lambda *_a: _async_val(None))

    async def authenticate(username, _password, _verify):
        if username == "starck":
            return users_by_token["jwt-42"]
        if username == "other":
            return users_by_token["jwt-43"]
        raise ValueError("bad credentials")

    monkeypatch.setattr(auth_mod, "authenticate", authenticate)
    monkeypatch.setattr(auth_mod, "create_tokens_pair", lambda subject: {"access_token": f"jwt-{subject}"})

    async def inspector(request):
        # Reads only: does not pop flashes or mutate the session.
        return JSONResponse(
            {
                "ws": getattr(request.state, "tenant_id", None),
                "flashes": len(request.session.get("_flashes", [])),
                "authenticated": bool(request.session.get("token")),
            }
        )

    async def bound_login_csrf(request):
        return JSONResponse({"csrf": issue_token(request)})

    async def rendered_home(request):
        return render(request, "web/login.html", next="")

    async def select_workspace_route(request):
        form = await request.form()
        return await auth_mod.select_workspace(
            request, tenant_id=int(form.get("tenant_id") or 0), token=str(form.get("_csrf", ""))
        )

    async def logout_route(request):
        form = await request.form()
        return await auth_mod.logout(request, token=str(form.get("_csrf", "")))

    async def login_route(request):
        form = await request.form()
        return await auth_mod.login_submit(
            request,
            username=str(form.get("username", "")),
            password=str(form.get("password", "")),
            next=str(form.get("next", "")),
            token=str(form.get("_csrf", "")),
        )

    mini = Starlette(
        routes=[
            Route("/login", inspector, methods=["GET"]),
            Route("/web/", rendered_home, methods=["GET"]),
            Route("/workspaces/select", select_workspace_route, methods=["POST"]),
            Route("/web/logout", logout_route, methods=["POST"]),
            Route("/web/login", bound_login_csrf, methods=["GET"]),
            Route("/web/login", login_route, methods=["POST"]),
        ]
    )
    mini.mount("/static", StaticFiles(directory=str(ROOT / "app" / "static")), name="static")
    mini.state.csrf_manager = CSRFTokenManager(secret_key="test-secret-p22-t141", expire_minutes=60 * 24)
    mini.add_middleware(TenantUIMiddleware)
    mini.add_middleware(SessionMiddleware, secret_key="test-secret-p22-t141", https_only=False)

    # Seed an active session in workspace 202 ("work") with a stale flash, no workspace cookie.
    async def seed_work_session(request):
        request.session["token"] = "jwt-42"
        request.session["app_tenant_id"] = 202
        request.session["_flashes"] = [{"kind": "error", "text": "Сессия истекла, попробуйте ещё раз"}]
        return JSONResponse({"csrf": request.app.state.csrf_manager.generate_token()})

    mini.router.routes.append(Route("/api/seed", seed_work_session, methods=["GET"]))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mini), base_url="http://localhost") as client:
        csrf_tok = (await client.get("/api/seed")).json()["csrf"]
        # Visiting an authenticated path syncs the persistent workspace cookie without consuming the flash.
        before = await client.get("/login")
        assert before.json() == {"ws": 202, "flashes": 1, "authenticated": True}
        assert client.cookies.get(COOKIE) == "42:202"

        # An expired CSRF token cannot log out: the stale flash is still present at the transition.
        mini.state.csrf_manager.expire_seconds = -1
        expired_logout = await client.post("/web/logout", data={"_csrf": csrf_tok})
        assert expired_logout.status_code == 302
        assert expired_logout.headers["cache-control"] == "private, no-store"
        assert (await client.get("/login")).json() == {"ws": 202, "flashes": 1, "authenticated": True}
        mini.state.csrf_manager.expire_seconds = 60 * 60 * 24

        # Logout preserves workspace 202 in the account-bound cookie and clears token and stale flashes.
        out = await client.post("/web/logout", data={"_csrf": csrf_tok})
        assert out.status_code == 302 and out.headers["cache-control"] == "private, no-store"
        assert client.cookies.get(COOKIE) == "42:202"
        assert (await client.get("/login")).json() == {"ws": None, "flashes": 0, "authenticated": False}

        # Unauthenticated redirect is also private, no-store.
        anon = await client.get("/web/", headers={"accept": "text/html"})
        assert anon.status_code == 302 and anon.headers["cache-control"] == "private, no-store"

        # Expired CSRF login is refused with uncacheable rendered HTML and leaves the session signed out.
        expired_login_csrf = (await client.get("/web/login")).json()["csrf"]
        mini.state.csrf_manager.expire_seconds = -1
        expired_login = await client.post(
            "/web/login", data={"username": "starck", "password": "pw", "_csrf": expired_login_csrf, "next": "/web/"}
        )
        assert expired_login.status_code == 403
        assert expired_login.headers["cache-control"] == "private, no-store"
        assert "Сессия истекла, попробуйте ещё раз" in expired_login.text
        assert (await client.get("/login")).json() == {"ws": None, "flashes": 0, "authenticated": False}
        mini.state.csrf_manager.expire_seconds = 60 * 60 * 24

        # Fresh login with the retained cookie restores workspace 202 ("work"), never 101 ("test"), no reselect.
        csrf_login = (await client.get("/web/login")).json()["csrf"]
        logged_in = await client.post(
            "/web/login",
            data={"username": "starck", "password": "pw", "_csrf": csrf_login, "next": "/web/"},
        )
        assert logged_in.status_code == 302 and logged_in.headers["cache-control"] == "private, no-store"
        assert client.cookies.get(COOKIE) == "42:202"
        assert (await client.get("/login")).json() == {"ws": 202, "flashes": 0, "authenticated": True}
        rendered = await client.get("/web/")
        assert rendered.status_code == 200 and rendered.headers["cache-control"] == "private, no-store"
        assert "Сессия истекла, попробуйте ещё раз" not in rendered.text

        # Workspace switch succeeds cleanly, updates preference to 101 and rejects a non-member as uncacheable redirect.
        fresh_csrf = mini.state.csrf_manager.generate_token()
        sw = await client.post("/workspaces/select", data={"tenant_id": "101", "_csrf": fresh_csrf})
        assert sw.status_code == 302 and sw.headers["cache-control"] == "private, no-store"
        assert client.cookies.get(COOKIE) == "42:101"
        assert (await client.get("/login")).json() == {"ws": 101, "flashes": 0, "authenticated": True}
        failed_switch = await client.post("/workspaces/select", data={"tenant_id": "999", "_csrf": fresh_csrf})
        assert failed_switch.status_code == 302 and failed_switch.headers["cache-control"] == "private, no-store"
        assert (await client.get("/login")).json() == {"ws": 101, "flashes": 0, "authenticated": True}
        assert client.cookies.get(COOKIE) == "42:101"

        # Expired CSRF workspace switch is refused with an explicit flash and no workspace change.
        mini.state.csrf_manager.expire_seconds = -1
        expired_switch = await client.post("/workspaces/select", data={"tenant_id": "202", "_csrf": fresh_csrf})
        assert expired_switch.status_code == 302
        assert expired_switch.headers["cache-control"] == "private, no-store"
        assert (await client.get("/login")).json() == {"ws": 101, "flashes": 1, "authenticated": True}
        assert client.cookies.get(COOKIE) == "42:101"
        mini.state.csrf_manager.expire_seconds = 60 * 60 * 24
        cleared = await client.get("/web/")
        assert cleared.status_code == 200 and cleared.headers["cache-control"] == "private, no-store"

        # Revoked membership falls back fail-closed to the remaining workspace and syncs the cookie.
        memberships_by_user[42] = [memberships_by_user[42][1]]
        revoked = await client.get("/login")
        assert revoked.json()["ws"] == 202
        assert client.cookies.get(COOKIE) == "42:202"

        # Account isolation: a second account keeps its remembered workspace in the shared cookie.
        second_csrf = mini.state.csrf_manager.generate_token()
        assert (await client.post("/web/logout", data={"_csrf": second_csrf})).status_code == 302
        second_login_csrf = (await client.get("/web/login")).json()["csrf"]
        second_login = await client.post(
            "/web/login", data={"username": "other", "password": "pw", "_csrf": second_login_csrf, "next": "/"}
        )
        assert second_login.status_code == 302
        assert (await client.get("/login")).json()["ws"] == 303
        assert client.cookies.get(COOKIE) == "42:202.43:303"


async def _async_val(val):
    return val


# ── AC 4: Shell user menu inline workspaces (<= 3) & clean role hints ───────


def test_shell_workspaces_inline_up_to_three_visual_active_and_clean_roles():
    ctx = _common_ctx()
    ctx["workspaces"] = [
        NS(tenant=NS(id=1, name="test"), active=True, is_owner=True, role="owner", role_label="Владелец"),
        NS(tenant=NS(id=2, name="work"), active=False, is_owner=True, role="owner", role_label="Владелец"),
        NS(tenant=NS(id=3, name="client"), active=False, is_owner=False, role="manager", role_label="Менеджер"),
    ]
    html = _templates().get_template("web/_shell_nav.html").render(**ctx, menu_id="desktop")
    dom = BeautifulSoup(html, "html.parser")

    # <= 3 workspaces render directly inline without <details> disclosure.
    assert dom.select_one("section.shell-workspaces-inline") is not None
    assert dom.select_one("details.shell-workspace-switcher") is None
    ws_text = dom.select_one("section.shell-workspaces-inline").get_text(" ", strip=True)
    assert "Активное" not in ws_text
    assert "Своё пространство" not in ws_text
    assert "Владелец" in ws_text
    assert "Менеджер" in ws_text
    assert "Доступ предоставлен" not in ws_text

    current = dom.select_one('.shell-workspace-current[aria-current="true"]')
    assert current is not None
    assert current.select_one(".shell-workspace-active-mark svg") is not None


@pytest.mark.parametrize("count", [3, 4])
@pytest.mark.parametrize("active_is_owner", [False, True])
def test_shell_role_labels_alone_for_active_and_inactive_non_owners(count, active_is_owner):
    ctx = _common_ctx()
    ctx["perms"] = NS(
        can=lambda *_a: True,
        can_manage_workspace=lambda _id: False,
        is_owner=active_is_owner,
        workspace_role="owner" if active_is_owner else "manager",
    )
    workspaces = [
        NS(
            tenant=NS(id=1, name="active"),
            active=True,
            is_owner=active_is_owner,
            role="owner" if active_is_owner else "manager",
            role_label="Владелец" if active_is_owner else "Менеджер",
        )
    ]
    for number in range(2, count + 1):
        workspaces.append(
            NS(
                tenant=NS(id=number, name=f"workspace-{number}"),
                active=False,
                is_owner=False,
                role="member" if number % 2 else "manager",
                role_label="Участник" if number % 2 else "Менеджер",
            )
        )
    ctx["workspaces"] = workspaces
    html = _templates().get_template("web/_shell_nav.html").render(**ctx, menu_id="desktop")
    dom = BeautifulSoup(html, "html.parser")
    if count <= 3:
        container = dom.select_one("section.shell-workspaces-inline")
        assert container is not None and dom.select_one("details.shell-workspace-switcher") is None
    else:
        container = dom.select_one("details.shell-workspace-switcher")
        assert container is not None and dom.select_one("section.shell-workspaces-inline") is None
    text = container.get_text(" ", strip=True)
    assert "Доступ предоставлен" not in text
    assert "Активное" not in text and "Своё пространство" not in text
    assert ("Владелец" if active_is_owner else "Менеджер") in text
    assert "Менеджер" in text and "Участник" in text
    current = container.select_one('.shell-workspace-current[aria-current="true"]')
    assert current is not None
    if not active_is_owner:
        assert "Менеджер" in current.get_text(" ", strip=True)
        assert "Владелец" not in current.get_text(" ", strip=True)
    inactive = container.select(f'button[aria-label*="workspace-"] .shell-menu-hint')
    assert [node.get_text(strip=True) for node in inactive] == [
        ("Участник" if number % 2 else "Менеджер") for number in range(2, count + 1)
    ]


def test_pack_agenda_keeps_closed_recurring_tasks_today_without_reopen_restriction():
    item = {
        "item_key": "plan:task:7:23",
        "id": 23,
        "title": "Закрытый повтор",
        "is_done": True,
        "recurring": True,
        "can_reopen": False,
        "completed_sort": 1,
    }
    groups = pack_agenda([item], {})
    assert [row["id"] for row in groups["completed"]] == [23]
    assert groups["completed"][0]["can_reopen"] is False


# ── AC 6, 7, 8, 9, 10: My Plan scope, scheduled check, centered dialog, right drawers ──


def _dashboard_for_plan():
    overdue = task(due_date=date(2026, 12, 19), priority="critical", status="in_progress", visibility="shared")
    sched_done = task(
        trigger_exists=True,
        trigger_enabled=True,
        trigger_next=NOW + timedelta(days=1),
        last_run_status="done",
        last_run_by_schedule=True,
        delegable=True,
    )
    sched_failed = task(
        trigger_exists=True,
        trigger_enabled=True,
        trigger_next=NOW + timedelta(hours=2),
        last_run_status="failed",
        last_run_by_schedule=True,
    )
    future_undated = task(priority="high")

    rows = []
    for tid, title, raw, extra in (
        (21, "Согласовать правки к запуску акции", overdue, {"can_delegate": False}),
        (17, "Ежедневный мониторинг упоминаний", sched_done, {"can_delegate": True}),
        (1, "Сбор дизайнеров на мероприятиях", sched_failed, {"can_delegate": False}),
        (99, "Задача без срока на будущее", future_undated, {"can_delegate": False}),
    ):
        desc = describe(raw, raw, NOW)
        rows.append(
            {
                **desc,
                "id": tid,
                "item_key": f"plan:task:7:{tid}",
                "title": title,
                "href": f"/web/tasks/{tid}",
                "stale_or_unavailable": False,
                "actor_state": None,
                "time_label": "10:00",
                "summary": "",
                "is_done": False,
                "can_complete": True,
                **extra,
            }
        )
    done_today = {
        **describe(task(due_date=date(2026, 12, 20)), task(due_date=date(2026, 12, 20)), NOW),
        "id": 22,
        "item_key": "plan:task:7:22",
        "title": "Обновить шаблон отчёта для команды",
        "href": "/web/tasks/22",
        "stale_or_unavailable": False,
        "actor_state": None,
        "time_label": "11:20",
        "summary": "",
        "is_done": True,
        "task_status": "done",
        "can_complete": False,
        "can_reopen": True,
    }
    rows.append(done_today)
    ag = pack_agenda(rows, {})
    assert any(r["id"] == 17 and r["schedule_run_done"] for r in ag["today"])
    assert any(r["id"] == 99 for r in ag["current"])

    snapshot = {
        "workspace_id": 7,
        "user_id": 10,
        "scope": "mine",
        "include_dismissed": False,
        "by_key": {
            "brief": {
                "status": "ok",
                "brief": {
                    "status": "ok",
                    "time_label": "22:31",
                    "warnings": [
                        {
                            "label": "ВКонтакте · требуется обновление доступа",
                            "href": "#today-attention",
                            "item_key": "vk1",
                        }
                    ],
                },
            },
            "today_plan": {"status": "ok", "items": ag["today"], "hidden_count": 0, "meta": {"agenda": ag}},
            "needs_action": {"status": "ok", "meta": {}},
            "awaiting_reply": {"title": "Ждут ответа", "status": "ok", "items": []},
            "decisions": {"title": "Ждут решения", "status": "ok", "items": []},
            "attention": {
                "status": "ok",
                "items": [
                    {
                        "item_key": "vk1",
                        "kind": "personal_connection",
                        "platform": "vk",
                        "connect_platform": "vk",
                        "connect_state": "renew",
                        "title": "ВКонтакте · требуется обновление доступа",
                        "summary": "Срок истёк",
                        "href": "/web/settings?tab=connections",
                        "stale_or_unavailable": True,
                    }
                ],
            },
        },
    }
    return _render_dashboard(snapshot, personal_feed={"status": "ok", "items": [], "has_older": False})


@pytest.mark.parametrize("width,theme", [(1440, "dark"), (390, "light")])
def test_today_plan_minimal_cards_centered_confirm_and_right_drawers(width, theme):
    from playwright.sync_api import expect, sync_playwright

    from tests.unit_web.test_p22_t127_result_answers import content, payload

    raw_html = _dashboard_for_plan()
    dom = BeautifulSoup(raw_html, "html.parser")

    # AC 6: No VK warning pill inside "Что требует внимания", kept in right sidebar.
    assert dom.select_one('[data-today-section="brief"] .today-brief-warnings') is None
    assert dom.select_one("#today-attention") is not None

    # AC 7: Undated/future task #99 is excluded from "Мой план"; scheduled task #17 (ran with done) is included and checked.
    plan = dom.select_one('[data-today-section="today_plan"]')
    assert plan is not None
    assert "ui-card" not in (plan.get("class") or [])
    assert plan.select_one('[data-today-item="plan:task:7:99"]') is None
    sched_cb = plan.select_one('input[type="checkbox"][data-today-complete="17"]')
    assert sched_cb is not None and sched_cb.has_attr("checked")
    failed_cb = plan.select_one('input[type="checkbox"][data-today-complete="1"]')
    assert failed_cb is not None and not failed_cb.has_attr("checked")

    # AC 8: Minimal /tasks-inspired cards — no #ID, no "В работе", no "Скрыть"/"Отложить".
    # P22-T147: overdue tasks display their priority badge; non-overdue rows omit it.
    plan_text = plan.get_text(" ", strip=True)
    for unwanted in ("#21", "#17", "#1", "#22", "В работе", "Закрыта сегодня"):
        assert unwanted not in plan_text
    assert "Критический приоритет" in plan.select_one('[data-agenda-group="overdue"]').get_text(" ", strip=True)
    assert "приоритет" not in plan.select_one('[data-agenda-group="today"]').get_text(" ", strip=True)
    assert not plan.select('button[value="snooze"], button[value="dismiss"]')
    assert not [a for a in plan.select("a.ui-button") if "Результаты" in a.get_text(" ", strip=True)]

    # Interactive Chromium verification of borderless plan, baseline-aligned "Управление", icon agent drawer, results title click, and centered confirm.
    doc = raw_html.replace(
        "<html>",
        f'<html lang="ru" data-theme="{theme}" class="{theme}"><head>'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        + "".join(
            f'<link rel="stylesheet" href="/static/css/{asset}.css">'
            for asset in (
                "theme",
                "ui",
                "shell",
                "work-redesign",
                "task-list",
                "task-editor",
                "chat",
                "today-agenda",
                "task-results",
            )
        )
        + "".join(
            f'<script defer src="/static/js/{asset}.js"></script>'
            for asset in ("shell", "today-actions", "task-results-modal", "task-editor-dialog")
        )
        + '</head><body class="ui-shell" data-shell-section="dashboard">',
    ).replace("</html>", "</body></html>")

    def serve(route):
        u = urlsplit(route.request.url)
        if u.netloc != "today.invalid":
            return route.abort()
        if u.path.startswith("/static/"):
            asset = ROOT / "app" / u.path.lstrip("/")
            return route.fulfill(path=asset) if asset.exists() else route.fulfill(status=404)
        if u.path.endswith("/results"):
            return route.fulfill(content_type="text/html; charset=utf-8", body=content(payload()))
        if u.path == "/web/tasks/21":
            from tests.unit_web.test_p22_t41_task_edit_ux import _detail_ctx

            manage_ctx = _detail_ctx(title="Согласовать правки к запуску акции")
            manage_ctx["task"]["id"] = 21
            manage_ctx["embedded_editor"] = True
            manage_ctx["request"] = NS(query_params={"tab": "manage", "embedded": "1"}, url=NS(path="/web/tasks/21"))
            manage_html = _templates().get_template("web/task_hub_detail.html").render(**manage_ctx)
            return route.fulfill(content_type="text/html; charset=utf-8", body=manage_html)
        if u.path == "/web/chat":
            q = parse_qs(u.query)
            return route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f"<html><body>Чат {q.get('conversation', [''])[0]}</body></html>",
            )
        return route.fulfill(content_type="text/html; charset=utf-8", body=doc)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": width, "height": 900}, color_scheme=theme, has_touch=width < 500)
        page.route("**/*", serve)
        page.goto("https://today.invalid/web/")

        # AC 9: "Мой план" has no border around it.
        borders = page.locator('[data-today-section="today_plan"]').evaluate(
            "el => { const s = getComputedStyle(el); return [s.borderTopWidth, s.borderRightWidth, s.borderBottomWidth, s.borderLeftWidth]; }"
        )
        assert borders == ["0px", "0px", "0px", "0px"]

        # AC 7: Closed-today task title has line-through strikethrough.
        deco = page.locator('[data-today-item="plan:task:7:22"] .today-done-title').evaluate(
            "el => getComputedStyle(el).textDecorationLine"
        )
        assert "line-through" in deco

        # AC 7: Clicking checkbox opens a centered modal dialog with task title, "Да, подтверждаю" and "Отмена".
        cb = page.locator('input[type="checkbox"][data-today-complete="21"]')
        cb.click()
        dlg = page.locator("#today-complete-dialog")
        expect(dlg).to_be_visible()
        expect(dlg).to_contain_text("Согласовать правки к запуску акции")
        expect(dlg.get_by_role("button", name="Да, подтверждаю")).to_be_visible()
        expect(dlg.get_by_role("button", name="Отмена")).to_be_visible()
        box = dlg.bounding_box()
        assert box is not None
        # Centered horizontally, not docked flush to the right edge.
        center_offset = abs((box["x"] + box["width"] / 2) - (width / 2))
        assert center_offset <= 24, f"Dialog not centered: {box} in viewport {width}"
        assert box["height"] < 500
        dlg.get_by_role("button", name="Отмена").click()
        expect(dlg).not_to_be_visible()

        # AC 8: Clicking task title opens #task-results-modal.
        page.locator('[data-today-item="plan:task:7:21"] a[data-task-results-open]').click()
        results_dlg = page.locator("#task-results-modal")
        expect(results_dlg).to_be_visible()
        page.keyboard.press("Escape")
        expect(results_dlg).not_to_be_visible()

        # AC 8 & AC 10: "Управление" opens right-hand unified task editor dialog.
        page.locator('[data-today-manage="21"]').click()
        editor_dlg = page.locator("dialog[data-unified-editor-dialog]")
        expect(editor_dlg).to_be_visible()
        editor_box = editor_dlg.bounding_box()
        assert editor_box is not None and abs((editor_box["x"] + editor_box["width"]) - width) <= 2
        manage_frame = page.frame_locator("dialog[data-unified-editor-dialog] iframe")
        expect(manage_frame.locator('[data-task-card="21"]')).to_be_visible()
        expect(manage_frame.locator("#task-editor-manage")).to_be_visible()
        expect(manage_frame.locator("#task-editor-manage")).to_contain_text("Автоматическое выполнение не настроено")
        expect(manage_frame.locator("#task-editor-manage")).to_contain_text("Результаты и история запусков")
        page.keyboard.press("Escape")
        expect(editor_dlg).not_to_be_visible()

        # AC 8 & AC 10: Circular icon "Поручить агенту" right of title opens right-hand #task-chat-drawer.
        agent_icon = page.locator('[data-today-item="plan:task:7:17"] [data-today-delegate]')
        title_box = page.locator('[data-today-item="plan:task:7:17"] .today-task-title').bounding_box()
        icon_box = agent_icon.bounding_box()
        if width >= 1024:
            assert title_box and icon_box and icon_box["x"] >= title_box["x"] + title_box["width"] - 2
        agent_icon.click()
        chat_drawer = page.locator("#task-chat-drawer")
        expect(chat_drawer).to_be_visible()
        chat_box = chat_drawer.bounding_box()
        assert chat_box is not None and abs((chat_box["x"] + chat_box["width"]) - width) <= 2
        chat_drawer.locator("[data-task-chat-close]").click()
        expect(chat_drawer).not_to_be_visible()
        browser.close()


@pytest.mark.parametrize("last_status", ["failed", "done", "pending", "running"])
def test_t141_f1_manual_run_never_checks_earlier_scheduled_success(last_status):
    row = task(
        trigger_exists=True,
        trigger_enabled=True,
        last_run_status=last_status,
        last_run_by_schedule=False,
        last_scheduled_run_status="done",
    )
    result = describe(row, row, NOW)
    assert result["schedule_run_done"] is False
    assert result["last_run_by_schedule"] is False


@pytest.mark.parametrize("last_status,checked", [("done", True), ("failed", False), ("unknown", False)])
def test_t141_f1_exhausted_disabled_trigger_retains_executed_occurrence(last_status, checked):
    row = task(
        trigger_exists=True,
        trigger_enabled=False,
        series_exhausted=True,
        recurrence="FREQ=DAILY;COUNT=1",
        due_date=NOW.date(),
        occurrence_index=1,
        last_run_status=last_status,
        last_run_by_schedule=True,
        last_scheduled_run_status=last_status,
    )
    result = describe(row, row, NOW)
    assert result is not None
    assert result["agenda_bucket"] == "today"
    assert result["schedule_run_done"] is checked


@pytest.mark.asyncio
async def test_t141_f1_auth_context_reset_respects_csrf_and_workspace_membership():
    from app.web import auth

    evidence = {"context_type": "document", "context_id": "secret", "boundary": "local_only", "tenant_id": 1}
    req = NS(
        session={"evidence_context": evidence},
        state=NS(web_user=NS(id=7), tenant_id=1, memberships=[NS(tenant_id=2)]),
        cookies={},
        headers={},
        url=NS(scheme="http"),
    )
    from app.admin.csrf import CSRFTokenManager

    manager = CSRFTokenManager(secret_key="t141-f1-context-reset")
    req.app = NS(state=NS(csrf_manager=manager))
    await auth.logout(req, token="invalid")
    assert req.session["evidence_context"] == evidence
    valid = manager.generate_token()
    await auth.select_workspace(req, tenant_id=999, token=valid)
    assert req.session["evidence_context"] == evidence
    await auth.select_workspace(req, tenant_id=2, token=valid)
    assert "evidence_context" not in req.session
    req.session["evidence_context"] = evidence
    await auth.logout(req, token=valid)
    assert "evidence_context" not in req.session


def test_t141_f1_configured_preview_uses_localized_platform_metadata():
    template = _templates().get_template("web/_sources_connect_panel.html")
    html = template.render(
        preview_only=True,
        configured_sources_preview=[
            {"name": "Сообщество", "platform": "vk", "platform_label": "ВКонтакте"},
            {"name": "Канал", "platform": "telegram", "platform_label": "Telegram"},
        ],
        automation={"platforms": {}},
    )
    dom = BeautifulSoup(html, "html.parser")
    assert [row.get_text(" ", strip=True) for row in dom.select("li")] == ["Сообщество ВКонтакте", "Канал Telegram"]
