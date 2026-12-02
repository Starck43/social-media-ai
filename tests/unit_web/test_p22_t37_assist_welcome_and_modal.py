"""Focused tests for P22-T37: experiential welcome, clean creation UI, header return icon, and compact padding."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.services.task_editor_drafts import MARKER
from app.web import chat as chat_routes
from app.web import task_compose

__source_only__ = True

ROOT = Path(__file__).resolve().parents[2]


def test_fresh_assist_welcome_uses_workspace_experience_and_questions():
    welcome = task_compose._build_assist_welcome(
        {
            "recent_tasks": ["Еженедельный разбор комментариев", "Контроль ответов VIP"],
            "sources": ["VK: Официальный канал", "Telegram: @support"],
            "scenarios": ["Анализ тональности и тем"],
        }
    )

    assert "Давайте соберём новую задачу с нуля." in welcome
    assert "Еженедельный разбор комментариев" in welcome
    assert "VK: Официальный канал" in welcome
    assert "Анализ тональности и тем" in welcome
    assert "1. **Цель и формат:**" in welcome
    assert "2. **Опора и данные:**" in welcome
    assert "3. **Результат и срок:**" in welcome
    assert "[[options:" in welcome


def test_fresh_assist_welcome_fallback_without_prior_experience():
    welcome = task_compose._build_assist_welcome({"recent_tasks": [], "sources": [], "scenarios": []})

    assert "Давайте соберём новую задачу с нуля." in welcome
    assert "Пока" in welcome or "пока нет готовых сценариев" in welcome
    assert "1. **Цель и формат:**" in welcome
    assert "[[options:" in welcome


def test_fresh_assist_draft_marker_is_hidden_from_visible_transcript():
    raw = MARKER + json.dumps(
        {
            "task_id": 12,
            "plan_revision": 0,
            "fresh_assist": True,
            "task": {"title": "Новая задача — уточнить с агентом"},
            "fields": {"rolling_days": "14", "schedule_time": "09:00"},
        },
        ensure_ascii=False,
    )
    assert chat_routes._editor_draft_display(raw) == ""

    transcript = chat_routes._display_transcript(
        [
            NS(id=1, role="user", content=raw, created_at=datetime(2026, 12, 2, 16, 43, tzinfo=timezone.utc)),
            NS(
                id=2,
                role="assistant",
                content="Давайте соберём новую задачу с нуля.\n\n1. Цель?\n\n[[options: Вариант A | Вариант B]]",
                created_at=datetime(2026, 12, 2, 16, 43, tzinfo=timezone.utc),
            ),
        ]
    )

    assert len(transcript) == 1
    assert transcript[0]["role"] == "assistant"
    assert transcript[0]["options"] == ["Вариант A", "Вариант B"]


@pytest.mark.asyncio
async def test_delegate_response_seeds_welcome_and_skips_robotic_prompt_on_fresh_assist(monkeypatch):
    save_draft_mock = AsyncMock(return_value={"task_id": 15, "task_version": 1, "fields": {}})
    seed_welcome_mock = AsyncMock(return_value=True)
    exp_mock = AsyncMock(return_value={"recent_tasks": ["Мониторинг"], "sources": ["TG"], "scenarios": []})

    monkeypatch.setattr(task_compose, "save_draft", save_draft_mock)
    monkeypatch.setattr(task_compose, "seed_assist_welcome", seed_welcome_mock)
    monkeypatch.setattr(task_compose, "_workspace_assist_experience", exp_mock)

    task = NS(id=15, version=1)
    form = {"rolling_days": "14"}
    res = await task_compose.delegate_response(task, form, is_fresh_assist=True)
    body = json.loads(res.body)

    assert res.status_code == 200
    assert body["is_fresh_assist"] is True
    assert body["prompt"] == ""
    save_draft_mock.assert_awaited_once_with(15, 1, form, fresh_assist=True)
    seed_welcome_mock.assert_awaited_once()
    seeded_text = seed_welcome_mock.await_args.args[1]
    assert "Мониторинг" in seeded_text and "TG" in seeded_text

    # Existing/pre-filled task still gets prompt and non-silent draft
    save_draft_mock.reset_mock()
    seed_welcome_mock.reset_mock()
    res_filled = await task_compose.delegate_response(task, form, is_fresh_assist=False)
    body_filled = json.loads(res_filled.body)
    assert body_filled["is_fresh_assist"] is False
    assert "Помоги завершить настройку" in body_filled["prompt"]
    save_draft_mock.assert_awaited_once_with(15, 1, form, fresh_assist=False)
    seed_welcome_mock.assert_not_awaited()


def test_modal_header_icon_only_back_no_premature_saved_task_and_no_bloat_padding():
    dialog_tpl = (ROOT / "app/web/templates/web/_task_editor_dialog.html").read_text(encoding="utf-8")
    create_tpl = (ROOT / "app/web/templates/web/task_quick_create.html").read_text(encoding="utf-8")
    chat_tpl = (ROOT / "app/web/templates/web/chat.html").read_text(encoding="utf-8")
    editor_css = (ROOT / "app/static/css/task-editor.css").read_text(encoding="utf-8")
    editor_js = (ROOT / "app/static/js/task-editor.js").read_text(encoding="utf-8")
    dialog_js = (ROOT / "app/static/js/task-editor-dialog.js").read_text(encoding="utf-8")

    # Header has icon-only return button
    assert "data-dialog-return-manual" in dialog_tpl
    assert 'class="ui-button ui-button-icon ui-button-quiet task-editor-dialog-return"' in dialog_tpl
    assert "icon('arrow-left')" in dialog_tpl

    # Premature copy & visible "Открыть сохранённую задачу" removed on creation
    assert "Задача сохранена. Обсудите детали с агентом" not in create_tpl
    assert "Открыть сохранённую задачу" not in create_tpl
    assert (
        '<a class="ui-button" data-saved-task target="_top" {% if not _has_real_saved_task %}hidden{% endif %}>Открыть задачу</a>'
        in create_tpl
    )

    # Sync between iframe and dialog header
    assert 'type: "task-editor-mode"' in editor_js
    assert 'type === "task-editor-mode"' in dialog_js
    assert "returnManualBtn" in dialog_js

    # Zero outer padding in agent modal mode & embedded chat
    assert ":has([data-editor-agent]:not([hidden])) .shell-content {\n    padding: 0;" in editor_css
    assert ".task-editor--panel:has(> [data-editor-agent]:not([hidden]))" in editor_css
    assert (
        'body[data-shell-section="chat"] .shell-content { flex: 1 1 auto; height: 100%; min-height: 0; margin: 0 !important; padding: 0;'
        in chat_tpl
    )


def test_browser_header_return_button_hidden_on_form_visible_in_agent_mode_and_resets_on_return():
    from urllib.parse import quote

    from jinja2 import ChoiceLoader, Environment, FileSystemLoader
    from playwright.sync_api import sync_playwright

    env = Environment(loader=ChoiceLoader([FileSystemLoader(ROOT / "app/web/templates")]), autoescape=True)
    env.filters["urlencode"] = lambda v: quote(str(v), safe="")
    env.filters["human_dt"] = lambda v, tz=None: str(v)
    env.filters["ui_label"] = str
    env.globals["url_for"] = lambda _name, path="": f"/static/{path.lstrip('/')}"
    env.globals["static_v"] = lambda path="": f"/static/{path.lstrip('/')}"
    env.globals["get_flashed_messages"] = lambda: []
    env.globals["current_locale"] = lambda: "ru"

    common = {
        "user": NS(id=8, username="starck", role=None, has_admin_access=lambda: False),
        "tenant": NS(id=1, name="Main"),
        "workspaces": [],
        "nav": [],
        "flashes": [],
        "theme": "dark",
        "locale": "ru",
        "perms": NS(
            can=lambda *_a: True, can_manage_workspace=lambda _id: False, is_owner=True, workspace_role="owner"
        ),
        "csrf": "csrf",
        "tabs": (("planner", "Задачи", "/tasks"),),
        "active_tab": "hub",
        "decisions": {"items": [], "total": 0},
        "can_create": True,
        "can_assist": True,
        "run_key": "rk",
        "pending_approvals_count": 0,
        "unread_notifications": 0,
        "notifications": [],
        "attention_summary": None,
        "dock_context": None,
        "member_level": None,
        "current_actor_id": 8,
    }
    hub_html = env.get_template("web/task_hub.html").render(
        **common,
        section="tasks",
        request=NS(query_params={}, url=NS(path="/web/tasks")),
        page={
            "items": [],
            "scope": "mine",
            "status_filter": "open",
            "priority_filter": "",
            "can_team": True,
            "can_manage": True,
            "next_before_id": None,
        },
    )
    form_html = env.get_template("web/task_quick_create.html").render(
        **common,
        section="tasks",
        request=NS(query_params={"embedded": "1"}, url=NS(path="/web/tasks/new")),
        form_values={},
        form_error=None,
        form_notice=None,
        edit_step="main",
        editing_task=None,
        compose_editor=False,
        embedded_editor=True,
        editor_query="?embedded=1",
        cancel_href="/web/tasks",
        plan_preview=None,
        automation={"platforms": {}, "sources": [], "scenarios": []},
        selected_sources=set(),
        context=None,
        members=[{"id": 8, "username": "starck"}],
        timezone_name="Europe/Moscow",
        origin=None,
        origin_id=None,
        boundary="cloud",
        thread_id=None,
    )
    chat_html = env.get_template("web/chat.html").render(
        **common,
        section="chat",
        request=NS(query_params={"embedded": "1", "conversation": "task:99"}, url=NS(path="/web/chat")),
        messages=[
            {
                "id": 1,
                "role": "assistant",
                "content": "<p>Давайте соберём новую задачу с нуля.</p>",
                "options": ["Мониторинг"],
                "created_at": "20:00",
            }
        ],
        is_owner=True,
        awaiting_confirmation=False,
        attachment_policy={"enabled": False},
        scoped_context=None,
        active_boundary="cloud",
        connector_search={"enabled": False, "devices": []},
        chat_model={"label": "Auto", "is_auto": True},
        conversation={
            "kind": "task",
            "value": "task:99",
            "task_id": 99,
            "title": "Новая задача",
            "available": True,
            "delegation": True,
            "scenario": "",
            "step": "",
            "reason": "",
        },
        conversation_value="task:99",
        conversation_tabs=[],
    )

    static_dir = ROOT / "app/static"
    with sync_playwright() as p:
        browser = p.webkit.launch()
        ctx = browser.new_context(viewport={"width": 1280, "height": 760})

        def route_handler(route):
            url = route.request.url
            if "/static/" in url:
                rel = url.split("/static/", 1)[1].split("?", 1)[0]
                fp = static_dir / rel
                ctype = (
                    "text/css"
                    if rel.endswith(".css")
                    else "application/javascript" if rel.endswith(".js") else "text/plain"
                )
                route.fulfill(status=200, content_type=ctype, body=fp.read_bytes() if fp.exists() else b"")
            elif "/web/tasks/new" in url and route.request.method == "POST":
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "task_id": 99,
                            "version": 1,
                            "chat_href": "http://test.local/web/chat?conversation=task:99&embedded=1",
                            "manual_href": "http://test.local/web/tasks/99/compose?embedded=1",
                            "card_href": "http://test.local/web/tasks/99",
                            "is_fresh_assist": True,
                            "prompt": "",
                        }
                    ),
                )
            elif "/web/tasks/99/compose" in url or "/web/tasks/new" in url:
                route.fulfill(status=200, content_type="text/html", body=form_html)
            elif "/web/chat" in url:
                route.fulfill(status=200, content_type="text/html", body=chat_html)
            elif "/web/tasks" in url:
                route.fulfill(status=200, content_type="text/html", body=hub_html)
            else:
                route.fulfill(status=200, content_type="text/html", body="")

        ctx.route("**/*", route_handler)
        page = ctx.new_page()
        page.goto("http://test.local/web/tasks")

        # 1. Open normal form modal -> header return icon MUST be hidden (computed display: none)
        page.click('a[href="/web/tasks/new"]')
        page.wait_for_selector("dialog[data-unified-editor-dialog][open]")
        ret_btn = page.locator("dialog[data-unified-editor-dialog] [data-dialog-return-manual]")
        assert ret_btn.evaluate("el => el.hidden") is True
        assert ret_btn.evaluate("el => getComputedStyle(el).display") == "none"
        assert not ret_btn.is_visible()

        # 2. Switch to agent mode via [data-task-delegate] -> header return icon becomes visible, saved link hidden, 0 padding
        outer_frame = page.frame_locator("dialog[data-unified-editor-dialog] > iframe")
        outer_frame.locator("[data-task-delegate]").click()
        page.wait_for_selector("dialog[data-unified-editor-dialog] [data-dialog-return-manual]:not([hidden])")
        assert ret_btn.is_visible()
        assert ret_btn.evaluate("el => getComputedStyle(el).display") in ("inline-flex", "flex")
        assert outer_frame.locator("[data-saved-task]").is_hidden()
        assert (
            outer_frame.locator(".shell-content").evaluate(
                "el => getComputedStyle(el).paddingTop + ' ' + getComputedStyle(el).paddingLeft"
            )
            == "0px 0px"
        )
        chat_frame = outer_frame.frame_locator("iframe[data-editor-chat]")
        assert (
            chat_frame.locator(".shell-content").evaluate(
                "el => getComputedStyle(el).paddingTop + ' ' + getComputedStyle(el).paddingLeft"
            )
            == "0px 0px"
        )

        # 3. Click header return icon -> returns to manual form and hides icon again
        ret_btn.click()
        outer_frame.locator("input[name='title']").wait_for(state="visible")
        assert ret_btn.evaluate("el => getComputedStyle(el).display") == "none"
        assert not ret_btn.is_visible()
        browser.close()
