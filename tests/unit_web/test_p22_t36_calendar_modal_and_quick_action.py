"""Focused tests for P22-T36: quick-action routing, unified list/calendar chrome, calendar modal, and drawer CSS."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from httpx import ASGITransport, AsyncClient
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, StrictUndefined

__source_only__ = True

ROOT = Path(__file__).resolve().parents[2]


def _templates():
    tpl_root = ROOT / "app/web/templates"
    env = Environment(
        loader=ChoiceLoader(
            [
                DictLoader(
                    {"web/base.html": "{% block page_actions %}{% endblock %}{% block content %}{% endblock %}"}
                ),
                FileSystemLoader(tpl_root),
            ]
        ),
        undefined=StrictUndefined,
        autoescape=True,
    )
    env.filters["urlencode"] = lambda value: quote(str(value), safe="")
    env.filters["human_dt"] = lambda value, tz=None: (
        f"{value:%d.%m %H:%M}" if hasattr(value, "strftime") else str(value)
    )
    return env


def _sample_card(task_id: int = 4) -> dict:
    return {
        "id": task_id,
        "title": "Подготовить отчёт за ноябрь",
        "description": "Свести метрики по каналам",
        "status": "todo",
        "status_label": "К выполнению",
        "priority": "high",
        "priority_label": "Высокий",
        "visibility": "private",
        "visibility_label": "Личная",
        "version": 7,
        "due_at": datetime(2026, 12, 2, 19, 30, tzinfo=timezone.utc),
        "due_date": None,
        "href": f"/web/tasks/{task_id}",
        "latest_run": None,
        "next_run_at": None,
        "delegable": True,
        "editable": True,
        "has_scenario": False,
        "scenario_name": "",
        "run_revision": None,
    }


@pytest_asyncio.fixture
async def task_client(monkeypatch):
    from app.web import task_surface as routes

    monkeypatch.setattr(routes, "get_current_user", lambda: NS(id=8))
    monkeypatch.setattr(routes, "current_tenant_id", lambda: 1, raising=False)
    monkeypatch.setattr(routes, "has_permission", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(routes, "add_flash", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        routes, "render", lambda _req, name, **ctx: HTMLResponse(f"{name}:{len(ctx.get('task_cards', {}))}")
    )
    app = FastAPI()
    app.include_router(routes.router)
    app.state.csrf_manager = NS(verify_token=lambda token: token == "valid")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, routes


@pytest.mark.asyncio
async def test_quick_action_and_compose_not_shadowed_by_closure_operation_route(task_client, monkeypatch):
    client, _routes = task_client
    quick_action_mock = AsyncMock(return_value="✓ Срок задачи перенесён на день вперёд")
    closure_mock = AsyncMock()
    compose_mock = AsyncMock(return_value=HTMLResponse("saved"))

    monkeypatch.setattr("app.services.workspace.task_hub.quick_action", quick_action_mock)
    monkeypatch.setattr("app.services.commands.task_closure.task_closure_service.confirm", closure_mock)
    monkeypatch.setattr("app.web.task_compose.save_existing", compose_mock)

    res = await client.post(
        "/tasks/4/quick-action",
        data={
            "_csrf": "valid",
            "expected_version": "7",
            "operation": "postpone",
            "return_to": "/web/tasks/calendar?scope=mine",
        },
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert res.headers["location"] == "/web/tasks/calendar?scope=mine"
    quick_action_mock.assert_awaited_once_with(4, operation="postpone", expected_version=7)
    closure_mock.assert_not_awaited()

    res_compose = await client.post("/tasks/4/compose", data={"_csrf": "valid"}, follow_redirects=False)
    assert res_compose.status_code == 200
    assert res_compose.text == "saved"

    res_close = await client.post(
        "/tasks/4/close",
        data={"_csrf": "valid", "confirmation": "tok", "confirm": "yes"},
        follow_redirects=False,
    )
    assert res_close.status_code == 303
    closure_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_calendar_route_hydrates_cards_and_applies_hub_filters(task_client, monkeypatch):
    client, _routes = task_client
    captured = {}

    monkeypatch.setattr(
        "app.services.workspace.task_surface.calendar_view",
        AsyncMock(
            return_value={
                "today": "2026-12-02",
                "year": 2026,
                "month": 12,
                "providers": [
                    {
                        "kind": "planner",
                        "status": "available",
                        "next_before_id": None,
                        "items": [
                            {
                                "key": "planner:4",
                                "title": "Подготовить отчёт за ноябрь",
                                "kind": "deadline",
                                "kind_label": "Срок",
                                "canonical_task_id": 4,
                                "href": "/tasks/4",
                                "date": "2026-12-02",
                                "time": "19:30",
                                "when": "2026-12-02T19:30+03:00",
                            },
                            {
                                "key": "planner:9",
                                "title": "Скрытая по фильтру задача",
                                "kind": "deadline",
                                "kind_label": "Срок",
                                "canonical_task_id": 9,
                                "href": "/tasks/9",
                                "date": "2026-12-03",
                                "time": "10:00",
                                "when": "2026-12-03T10:00+03:00",
                            },
                        ],
                    }
                ],
            }
        ),
    )

    cards_mock = AsyncMock(return_value={4: _sample_card(4)})
    monkeypatch.setattr("app.services.workspace.task_hub.task_cards_by_ids", cards_mock)
    monkeypatch.setattr(
        "app.services.workspace.task_hub.pending_decisions",
        AsyncMock(return_value={"items": [], "total": 0}),
    )
    monkeypatch.setattr("app.web.task_surface._can_assist", AsyncMock(return_value=True))
    monkeypatch.setattr("app.core.tenant_context.current_tenant_id", lambda: 1)

    def _capture(_req, template_name, **ctx):
        captured["template"] = template_name
        captured.update(ctx)
        return HTMLResponse("ok")

    monkeypatch.setattr("app.web.task_surface.render", _capture)

    res = await client.get("/tasks/calendar?scope=team&status=todo&priority=high&year=2026&month=12")
    assert res.status_code == 200
    cards_mock.assert_awaited_once_with([4, 9], scope="team", status="todo", priority="high")
    assert captured["page"]["scope"] == "team"
    assert captured["page"]["status_filter"] == "todo"
    assert captured["page"]["priority_filter"] == "high"
    assert [item["canonical_task_id"] for item in captured["providers"][0]["items"]] == [4]


def test_list_and_calendar_share_chrome_and_calendar_reuses_list_item_card_in_modal():
    env = _templates()
    card = _sample_card(4)
    shared = {
        "tabs": (("calendar", "Календарь", "/tasks/calendar"),),
        "active_tab": "calendar",
        "perms": NS(can=lambda _r, _a: True),
        "csrf": "csrf-tok",
        "decisions": {"items": [], "total": 0},
        "can_create": True,
        "can_assist": True,
        "run_key": "rk",
        "user": None,
        "tenant": None,
        "request": NS(query_params={}),
    }
    list_html = env.get_template("web/task_hub.html").render(
        **shared,
        page={
            "items": [card],
            "scope": "mine",
            "status_filter": "open",
            "priority_filter": "",
            "can_team": True,
            "can_manage": True,
            "next_before_id": None,
        },
    )
    cal_html = env.get_template("web/task_calendar.html").render(
        **shared,
        today="2026-12-02",
        year=2026,
        month=12,
        page={
            "items": [card],
            "scope": "mine",
            "status_filter": "open",
            "priority_filter": "",
            "can_team": True,
            "can_manage": True,
        },
        task_cards={4: card},
        providers=[
            {
                "kind": "planner",
                "status": "available",
                "next_before_id": None,
                "items": [
                    {
                        "key": "planner:4",
                        "title": card["title"],
                        "kind": "deadline",
                        "kind_label": "Срок",
                        "canonical_task_id": 4,
                        "href": "/tasks/4",
                        "date": "2026-12-02",
                        "time": "19:30",
                        "when": "2026-12-02T19:30+03:00",
                    }
                ],
            }
        ],
    )

    for html in (list_html, cal_html):
        assert "data-unified-task-editor" in html
        assert "Новая задача" in html
        assert "Создать с агентом" not in html
        assert "/web/tasks/new?assist=1" not in html
        assert "Список" in html and "Календарь" in html
        assert "Мои" in html and "Команда" in html
        assert 'name="status"' in html and 'name="priority"' in html
        assert "Ждут моего решения · нет" not in html
        assert "Поручить агенту" in html
        assert "Действия" in html
        assert 'action="/web/tasks/4/quick-action"' in html
        assert 'id="task-chat-drawer"' in html
        assert "data-unified-editor-dialog" in html

    assert "data-calendar-task-dialog" in cal_html
    assert 'data-calendar-card-template="4"' in cal_html
    assert 'data-calendar-card-id="4"' in cal_html
    assert (
        'name="return_to" value="/web/tasks/calendar?scope=mine&amp;status=open&amp;year=2026&amp;month=12"' in cal_html
    )


def test_icons_modal_scroll_and_button_alignment_contracts():
    icons_tpl = (ROOT / "app/web/templates/web/_icons.html").read_text(encoding="utf-8")
    for icon_name in ("bolt", "sliders", "search", "tasks", "arrow-right", "folder"):
        assert f"'{icon_name}':" in icons_tpl

    env = _templates()
    env.filters["ui_label"] = str
    macro_rendered = env.from_string('{% from "web/_macros.html" import icon %}{{ icon("bolt") }}').render()
    assert 'class="ui-icon' in macro_rendered and "M13 3" in macro_rendered

    task_editor_css = (ROOT / "app/static/css/task-editor.css").read_text(encoding="utf-8")
    ui_css = (ROOT / "app/static/css/ui.css").read_text(encoding="utf-8")
    detail_tpl = (ROOT / "app/web/templates/web/task_hub_detail.html").read_text(encoding="utf-8")
    create_tpl = (ROOT / "app/web/templates/web/task_quick_create.html").read_text(encoding="utf-8")

    assert ":is(a, button).ui-control" in ui_css
    assert "gap: .5rem" in ui_css
    assert ".ui-shell .task-drawer-quick-btn" in task_editor_css
    assert "min-height: 0;" in task_editor_css
    assert "height: auto;\n    min-height: 100%;\n    overflow: visible;" in task_editor_css
    assert "height: auto; min-height: 100%; overflow: visible;" in detail_tpl
    assert "height: auto; min-height: 100%; overflow: visible;" in create_tpl
