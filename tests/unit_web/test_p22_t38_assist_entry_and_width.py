"""Focused tests for P22-T38: single /web/tasks/new entry, substantive prompt branching, and full modal chat width."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
from jinja2 import ChoiceLoader, Environment, FileSystemLoader
from playwright.sync_api import sync_playwright

from app.web import task_compose

__source_only__ = True

ROOT = Path(__file__).resolve().parents[2]


def test_only_new_task_button_remains_and_assist_autojump_removed():
    actions_tpl = (ROOT / "app/web/templates/web/_task_hub_actions.html").read_text(encoding="utf-8")
    editor_js = (ROOT / "app/static/js/task-editor.js").read_text(encoding="utf-8")
    base_tpl = (ROOT / "app/web/templates/web/base.html").read_text(encoding="utf-8")

    assert "/web/tasks/new" in actions_tpl
    assert "Новая задача" in actions_tpl
    assert "assist=1" not in actions_tpl
    assert "Создать с агентом" not in actions_tpl
    assert 'searchParams.get("assist")' not in editor_js
    assert "static_v('css/ui.css')" in base_tpl
    assert "static_v('css/theme.css')" in base_tpl


@pytest.mark.parametrize(
    ("form", "title", "desc", "expected"),
    [
        ({"priority": "high", "visibility": "shared", "assignee_id": "2", "task_type": "manual"}, "", "", False),
        (
            {"priority": "medium", "rolling_days": "14", "schedule_time": "09:00"},
            "Новая задача — уточнить с агентом",
            "",
            False,
        ),
        ({"priority": "medium"}, "Новая задача", "   ", False),
        ({"priority": "medium"}, "Еженедельный отчёт по VK", "", True),
        ({"priority": "medium"}, "", "Проверить упоминания бренда за 7 дней", True),
        ({"queries": "ремонт", "scenario_id": "", "source_ids": []}, "", "", True),
        ({"queries": "", "scenario_id": "5", "source_ids": []}, "Новая задача — уточнить с агентом", "", True),
        ({"queries": "", "scenario_id": "", "source_ids": ["3"]}, "", "", True),
    ],
)
def test_has_substantive_task_input_ignores_metadata_defaults(form, title, desc, expected):
    assert task_compose.has_substantive_task_input(form, title=title, description=desc) is expected


@pytest.mark.asyncio
async def test_substantive_task_prompt_is_human_and_never_leaks_tool_names(monkeypatch):
    monkeypatch.setattr(
        task_compose, "save_draft", AsyncMock(return_value={"task_id": 21, "task_version": 1, "fields": {}})
    )
    task = NS(id=21, version=1, title="Анализ отзывов клиентов", description="Собрать негатив за неделю")
    res = await task_compose.delegate_response(task, {"priority": "high"}, is_fresh_assist=False)
    body = json.loads(res.body)

    assert res.status_code == 200
    assert "Анализ отзывов клиентов" in body["prompt"]
    assert "Собрать негатив за неделю" in body["prompt"]
    assert "work_task_get" not in body["prompt"]
    assert "work_task_edit" not in body["prompt"]


def test_browser_agent_chat_fills_full_modal_width_not_300px_and_hides_placeholder_open_task():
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
    placeholder_task = NS(id=99, version=1, title="Новая задача — уточнить с агентом", description="")
    compose_html = env.get_template("web/task_quick_create.html").render(
        **common,
        section="tasks",
        request=NS(query_params={"embedded": "1"}, url=NS(path="/web/tasks/99/compose")),
        form_values={"title": placeholder_task.title, "description": ""},
        form_error=None,
        form_notice=None,
        edit_step="main",
        editing_task=placeholder_task,
        compose_editor=True,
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
                "options": ["Разовая задача или напоминание"],
                "created_at": "20:40",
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
            "title": "Новая задача — уточнить с агентом",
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
            elif "/web/tasks/99/compose" in url and route.request.method == "POST":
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
                route.fulfill(status=200, content_type="text/html", body=compose_html)
            elif "/web/chat" in url:
                route.fulfill(status=200, content_type="text/html", body=chat_html)
            elif "/web/tasks" in url:
                route.fulfill(status=200, content_type="text/html", body=hub_html)
            else:
                route.fulfill(status=200, content_type="text/html", body="")

        ctx.route("**/*", route_handler)
        page = ctx.new_page()
        page.goto("http://test.local/web/tasks")
        assert page.locator('a[href="/web/tasks/new?assist=1"]').count() == 0

        page.click('a[href="/web/tasks/new"]')
        page.wait_for_selector("dialog[data-unified-editor-dialog][open]")
        outer_frame = page.frame_locator("dialog[data-unified-editor-dialog] > iframe")
        outer_frame.locator("[data-task-delegate]").click()
        page.wait_for_selector("dialog[data-unified-editor-dialog] [data-dialog-return-manual]:not([hidden])")

        # Placeholder compose task keeps "Открыть задачу" hidden
        assert outer_frame.locator("[data-saved-task]").is_hidden()

        # Verify full modal width (NOT 300px intrinsic iframe column shrink!)
        dialog_width = page.locator("dialog[data-unified-editor-dialog]").evaluate(
            "el => el.getBoundingClientRect().width"
        )
        outer_client_width = outer_frame.locator("body").evaluate("el => el.clientWidth")
        chat_iframe_width = outer_frame.locator("iframe[data-editor-chat]").evaluate(
            "el => el.getBoundingClientRect().width"
        )
        assert (
            chat_iframe_width >= 580 and chat_iframe_width >= outer_client_width - 2
        ), f"Narrow chat iframe width: {chat_iframe_width} vs body {outer_client_width} / dialog {dialog_width}"
        chat_frame = outer_frame.frame_locator("iframe[data-editor-chat]")
        chat_window_width = chat_frame.locator(".chat-window").evaluate("el => el.getBoundingClientRect().width")
        assert (
            chat_window_width >= chat_iframe_width - 4
        ), f"Narrow .chat-window width: {chat_window_width} vs {chat_iframe_width}"
        browser.close()
