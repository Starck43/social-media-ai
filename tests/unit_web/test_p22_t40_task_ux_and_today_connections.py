"""Focused tests for P22-T40: task edit modal/full-page UX, setup wizard, list navigation, and Today connections."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import quote

import httpx
import pytest
from jinja2 import ChoiceLoader, Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parents[2]
__source_only__ = True


def _templates() -> Environment:
    env = Environment(loader=ChoiceLoader([FileSystemLoader(ROOT / "app/web/templates")]), autoescape=True)
    env.filters["urlencode"] = lambda v: quote(str(v), safe="")
    env.filters["human_dt"] = lambda v, tz=None: str(v)
    env.filters["ui_label"] = str
    env.globals["url_for"] = lambda _name, path="": f"/static/{path.lstrip('/')}"
    env.globals["static_v"] = lambda path="": f"/static/{path.lstrip('/')}"
    env.globals["get_flashed_messages"] = lambda: []
    env.globals["current_locale"] = lambda: "ru"
    return env


def _common_ctx() -> dict:
    return {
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
        "tabs": (("tasks", "Поручения агенту", "/web/tasks"), ("calendar", "Календарь", "/web/tasks/calendar")),
        "active_tab": "tasks",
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


def _detail_ctx(*, has_scenario: bool = False, closed: bool = False, embedded: bool = False) -> dict:
    actions = []
    if not closed:
        actions.extend([{"reference": "edit", "label": "Редактировать"}, {"reference": "close", "label": "Закрыть"}])
    else:
        actions.append({"reference": "reopen", "label": "Вернуть в работу"})
    actions.append({"reference": "delete", "label": "Удалить"})
    if not closed:
        actions.append(
            {
                "reference": "open_task_chat",
                "label": "Чат с агентом",
                "conversation": "task:9",
                "href": "/web/chat?conversation=task:9",
            }
        )
    if has_scenario and not closed:
        actions.append(
            {
                "reference": "delegate_task",
                "label": "Поручить агенту",
                "conversation": "task:9",
                "href": "/web/chat?conversation=task:9",
                "scenario": "Разбор комментариев",
                "step": "analyze",
            }
        )
        actions.append({"reference": "run", "label": "Запустить", "revision": 2})
    return {
        **_common_ctx(),
        "section": "tasks",
        "embedded_editor": embedded,
        "request": NS(query_params={"embedded": "1"} if embedded else {}, url=NS(path="/web/tasks/9")),
        "task": {
            "id": 9,
            "version": 3,
            "title": "Проверить отклики по рекламе",
            "description": "Собрать комментарии за неделю",
            "status": "done" if closed else "todo",
            "status_label": "Готово" if closed else "Ожидает",
            "priority": "medium",
            "visibility": "private",
            "visibility_label": "Личная",
            "assignee_id": 8,
            "can_share": True,
            "recurrence": None,
            "has_scenario": has_scenario,
            "scenario_name": "Разбор комментариев" if has_scenario else "",
            "trigger": {"enabled": True, "cron": "0 9 * * *", "timezone": "Europe/Moscow"} if has_scenario else None,
            "participants": [],
            "due_input": "",
            "due_time_input": "",
        },
        "actions": {"version": 3, "actions": actions, "pending_decisions": [], "latest_run": None},
        "receipts": [],
        "can_manage": True,
        "members": [{"id": 8, "username": "starck"}],
    }


def test_task_edit_header_tabs_dissolved_manage_single_setup_and_conditional_agent():
    env = _templates()

    # 1. Open existing task WITHOUT scenario -> #id in main heading, Управление + Редактировать + Чат с агентом tabs
    html_no_scenario = env.get_template("web/task_hub_detail.html").render(**_detail_ctx(has_scenario=False))
    assert '<h1 id="page-heading">#9: Проверить отклики по рекламе</h1>' in html_no_scenario
    assert "task-drawer-heading" not in html_no_scenario
    assert html_no_scenario.index("task-drawer-top-bar") < html_no_scenario.index("task-drawer-shell")
    shell_start = html_no_scenario.split('aria-label="Карточка задачи">', 1)[1].lstrip()
    assert shell_start.startswith('<div class="task-drawer-tabs"')

    # Redundant legacy links removed; unconfigured task shows setup choice block with Мастер настройки + Поручить агенту
    assert "Источники, сценарий и расписание" not in html_no_scenario
    assert "Мастер настройки с агентом" not in html_no_scenario
    assert "Обсудить с агентом" not in html_no_scenario
    assert "Переключиться к агенту-помощнику" not in html_no_scenario
    assert 'href="/web/tasks/9/automation?step=type"' in html_no_scenario
    assert "Мастер настройки" in html_no_scenario
    assert "Чат с агентом" in html_no_scenario
    assert "data-setup-choice-block" in html_no_scenario
    assert "Поручить агенту" in html_no_scenario

    # Item 6: no ui-card on full-container task-editor--panel
    assert 'class="ui-card task-editor--panel task-drawer-shell"' not in html_no_scenario

    # P22-T41: Управление tab restored with close & delete at bottom
    assert 'data-hub-tab-btn="manage"' in html_no_scenario
    assert "Управление" in html_no_scenario
    assert 'action="/web/tasks/9/close/preview"' in html_no_scenario
    assert "Завершить задачу" in html_no_scenario
    assert 'action="/web/tasks/9/delete/preview"' in html_no_scenario
    assert "Удалить задачу" in html_no_scenario
    assert "data-drawer-close>Закрыть<" in html_no_scenario or ">Закрыть<" in html_no_scenario

    # 2. A configured task with its scenario connected keeps only the dialog:
    # the wizard and delegation are onboarding offers and are not shown again.
    configured = _detail_ctx(has_scenario=True)
    configured["task"]["plan_values"] = {"task_type": "social", "source_ids": []}
    html_with_scenario = env.get_template("web/task_hub_detail.html").render(**configured)
    assert "Поручить агенту" not in html_with_scenario
    assert "Мастер настройки" not in html_with_scenario
    assert "Чат с агентом" in html_with_scenario
    assert 'data-hub-tab-btn="agent"' not in html_with_scenario
    assert 'action="/web/tasks/9/close/preview"' in html_with_scenario
    assert 'action="/web/tasks/9/delete/preview"' in html_with_scenario

    # 2b. A new placeholder task has no configured plan yet: it shows the setup choice
    # block («Мастер настройки» + «Поручить агенту») alongside «Чат с агентом».
    new_ctx = _detail_ctx(has_scenario=False)
    new_ctx["task"]["title"] = "Новая задача — уточнить с агентом"
    new_ctx["task"]["description"] = ""
    html_new_assist = env.get_template("web/task_hub_detail.html").render(**new_ctx)
    assert "Поручить агенту" in html_new_assist
    assert "Чат с агентом" in html_new_assist

    # 2c. Non-editable viewer defaults to manage tab and hides edit summary pane
    ro_ctx = _detail_ctx(has_scenario=False)
    ro_ctx["can_manage"] = False
    html_ro = env.get_template("web/task_hub_detail.html").render(**ro_ctx)
    assert 'data-hub-tab-btn="manage"' in html_ro
    assert 'aria-selected="true"' in html_ro
    assert '<div class="task-drawer-pane" id="task-editor-summary" data-hub-tab-pane="edit" hidden>' in html_ro

    # 3. Closed task hides "Завершить задачу" and "Поручить агенту", retains delete + reopen
    html_closed = env.get_template("web/task_hub_detail.html").render(**_detail_ctx(closed=True))
    assert "Завершить задачу" not in html_closed
    assert "Поручить агенту" not in html_closed
    assert "Вернуть в работу" in html_closed
    assert 'action="/web/tasks/9/delete/preview"' in html_closed


def test_task_list_title_opens_full_container_and_scenario_hides_list_delegate():
    env = _templates()
    no_scenario_item = {
        "id": 11,
        "title": "Ручная задача",
        "description": "",
        "status": "todo",
        "status_label": "К выполнению",
        "priority": "medium",
        "priority_label": "Обычный",
        "visibility_label": "Личная",
        "href": "/web/tasks/11",
        "delegable": False,
        "has_scenario": False,
        "scenario_name": "",
        "due_at": None,
        "due_date": None,
        "next_run_at": None,
        "latest_run": None,
        "version": 1,
    }
    with_scenario_item = {
        **no_scenario_item,
        "id": 12,
        "title": "Автоматическая задача",
        "href": "/web/tasks/12",
        "has_scenario": True,
        "scenario_name": "Сводка VK",
        "delegable": True,
    }
    html = env.get_template("web/_task_item_card.html").render(
        item=no_scenario_item, csrf="csrf", can_assist=True
    ) + env.get_template("web/_task_item_card.html").render(item=with_scenario_item, csrf="csrf", can_assist=True)

    # P22-T54 supersedes Item 9: task title opens fullscreen results modal, while edit stays in Действия
    assert '<a class="task-hub-title" href="/web/tasks/11/results"' in html
    assert 'data-task-results-open="/web/tasks/11/results"' in html
    title_anchor = html.split('class="task-hub-title"', 1)[1].split("</a>", 1)[0]
    assert "data-unified-task-editor" not in title_anchor
    assert 'data-task-edit-href="/web/tasks/11?edit=1#task-editor-summary"' in html
    # Only the task WITH a scenario gets «Поручить агенту»; both have a dialog.
    assert html.count("Поручить агенту") == 1
    assert html.count("Чат с агентом") == 2


@pytest.mark.asyncio
async def test_embedded_save_stays_in_modal_and_automation_opens_directly_on_type(monkeypatch):
    from fastapi import FastAPI
    from starlette.middleware.sessions import SessionMiddleware

    from app.services.planner import canonical_tasks as ct_mod
    from app.services.workspace import task_hub as hub_mod
    from app.web import deps as deps_mod
    from app.web import task_editor as editor_mod
    from app.web import task_surface

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret")
    app.state.csrf_manager = NS(verify_token=lambda token: token == "ok", generate_token=lambda: "ok")
    app.include_router(task_surface.router, prefix="/web")

    monkeypatch.setattr(deps_mod, "ensure_csrf", lambda *_a, **_k: True)
    monkeypatch.setattr(task_surface, "ensure_csrf", lambda *_a, **_k: True)
    monkeypatch.setattr(task_surface, "add_flash", lambda *_a, **_kwargs: None)
    monkeypatch.setattr(
        task_surface,
        "render",
        lambda _req, name, **ctx: __import__("fastapi.responses", fromlist=["HTMLResponse"]).HTMLResponse(
            _templates().get_template(name).render(**{**_common_ctx(), "request": _req, **ctx})
        ),
    )
    monkeypatch.setattr(task_surface, "has_permission", lambda *_a, **_k: True)
    monkeypatch.setattr(
        task_surface, "get_current_user", lambda: NS(id=8, username="starck", role=None, is_active=True)
    )
    monkeypatch.setattr(
        ct_mod.task_service,
        "update",
        lambda *_a, **_k: __import__("asyncio").sleep(
            0, result=NS(id=9, version=4, timezone="Europe/Moscow", due_at=None)
        ),
    )
    monkeypatch.setattr(
        hub_mod,
        "reschedule",
        lambda *_a, **_k: __import__("asyncio").sleep(0, result=None),
    )

    async def _fake_load(task_id: int):
        return NS(id=task_id, version=3, title="Задача", description=""), {}

    async def _fake_opts():
        return {
            "platforms": {"vk": "ВКонтакте"},
            "connections": [],
            "sources": [],
            "scenarios": [],
            "can_digest": False,
        }

    async def _fake_members():
        return [{"id": 8, "username": "starck"}]

    async def _fake_can_assist():
        return True

    monkeypatch.setattr(editor_mod, "load_editor_task", _fake_load)
    monkeypatch.setattr(editor_mod, "editor_options", _fake_opts)
    monkeypatch.setattr(hub_mod, "members", _fake_members)
    monkeypatch.setattr(task_surface, "_can_assist", _fake_can_assist)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
        # 1. Embedded save redirects back into the same modal with saved=1 (never /web/tasks)
        res_edit = await client.post(
            "/web/tasks/9/edit",
            data={"_csrf": "ok", "expected_version": "3", "title": "Новое название", "embedded": "1"},
            follow_redirects=False,
        )
        assert res_edit.status_code == 303
        assert res_edit.headers["location"] == "/web/tasks/9?embedded=1&edit=1&saved=1#task-editor-summary"

        # 2. Save-and-close redirects to embedded close=1
        res_close = await client.post(
            "/web/tasks/9/edit",
            data={
                "_csrf": "ok",
                "expected_version": "3",
                "title": "Новое название",
                "embedded": "1",
                "close_after_save": "1",
            },
            follow_redirects=False,
        )
        assert res_close.status_code == 303
        assert res_close.headers["location"] == "/web/tasks/9?embedded=1&close=1"

        # 3. GET /web/tasks/9/automation lands directly on step="type" radio buttons without Настроить выполнение screen
        res_auto = await client.get("/web/tasks/9/automation?embedded=1")
        assert res_auto.status_code == 200
        assert 'data-initial-step="type"' in res_auto.text
        assert 'name="task_type"' in res_auto.text

        # 4. Embedded delete confirmation closes parent modal via postMessage instead of rendering /web/tasks inside iframe
        from app.services.commands import task_deletion as td_mod

        async def _fake_delete_confirm(*_a, **_k):
            return None

        monkeypatch.setattr(td_mod.task_deletion_service, "confirm", _fake_delete_confirm)
        res_del = await client.post(
            "/web/tasks/9/delete",
            data={"_csrf": "ok", "confirmation": "tok", "scope": "occurrence", "confirm": "yes", "embedded": "1"},
            follow_redirects=False,
        )
        assert res_del.status_code == 200
        assert "task-editor-close" in res_del.text


@pytest.mark.asyncio
async def test_today_connections_show_real_social_and_mail_status_and_clean_rows():
    from test_p20_t07_today_home import ALL_RIGHTS, FakePerms, _render_dashboard

    from app.services.workspace.today import TodayProjection

    class LiveShapeRepo:
        async def brief(self, *_a):
            return None

        async def pending_actions(self, *_a, **_k):
            return []

        async def pending_commands(self, *_a, **_k):
            return []

        async def command_decisions(self, *_a, **_k):
            return []

        async def pending_outbox(self, *_a, **_k):
            return []

        async def planner_tasks(self, *_a, **_k):
            return []

        async def followups(self, *_a, **_k):
            return []

        async def upcoming_agent_tasks(self, *_a, **_k):
            return []

        async def personal_connections(self, *_a):
            return []

        async def personal_connections_overview(self, *_a):
            return [
                NS(platform="telegram", state="reauth", needs_action=True, can_connect=True, detail=""),
                NS(platform="vk", state="missing", needs_action=True, can_connect=True, detail=""),
            ]

        async def workspace_connections(self, *_a, **_k):
            return []

        async def digest_runs(self, *_a, **_k):
            return []

        async def budget_status(self, *_a):
            return None

    perms = FakePerms(ALL_RIGHTS, is_owner=True, workspace_role="OWNER")
    proj = TodayProjection(
        workspace_id=7,
        user_id=10,
        perms=perms,
        repository=LiveShapeRepo(),
        now=datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc),
    )
    snap = await proj.snapshot(merged_results=[])
    items = snap["by_key"]["attention"]["items"]
    titles = [it["title"] for it in items]
    # Only previously configured connections that stopped working are surfaced;
    # unconfigured VK ("missing") and unconfigured Mail must NOT clutter Today.
    assert any("Telegram" in t for t in titles)
    assert not any("ВКонтакте" in t for t in titles)
    assert not any("Почта" in t for t in titles)
    assert items[0]["connect_platform"] == "telegram"

    html = _render_dashboard(snap, perms=perms)
    assert "today-connections-list" in html
    assert "today-connection-row" in html
    assert 'data-dialog-open="source-connect-dialog"' in html
    assert 'data-source-connect="telegram"' in html
    assert "Переподключить" in html
    assert "Подключить почту" not in html
    assert "Восстановить →" not in html

    # Healthy configured connections (even without mail configured) produce the clean OK state.
    class CloudOnlyRepo(LiveShapeRepo):
        async def personal_connections_overview(self, *_a):
            return [
                NS(platform="telegram", state="connected", needs_action=False, can_connect=True, detail=""),
                NS(platform="vk", state="connected", needs_action=False, can_connect=True, detail=""),
            ]

        async def workspace_connections(self, *_a, **_k):
            return [
                NS(
                    tenant_id=7,
                    id=5,
                    provider_id="mailru_cloud",
                    platform="mailru_cloud",
                    label="Облако Mail.ru",
                    state="verified",
                    last_error_code=None,
                    updated_at=None,
                )
            ]

    cloud_snap = await TodayProjection(
        workspace_id=7,
        user_id=10,
        perms=perms,
        repository=CloudOnlyRepo(),
        now=datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc),
    ).snapshot(merged_results=[])
    assert cloud_snap["by_key"]["attention"]["items"] == []
    assert "Нет известных проблем с подключениями и доставкой." in _render_dashboard(cloud_snap, perms=perms)

    # Configured workspace connection with error/reauth IS surfaced with 1-click reconnect platform.
    class BrokenMailRepo(CloudOnlyRepo):
        async def workspace_connections(self, *_a, **_k):
            return [
                NS(
                    tenant_id=7,
                    id=6,
                    provider_id="yandex_mail",
                    platform="email",
                    label="Рабочая почта",
                    state="failed",
                    last_error_code="auth_expired",
                    updated_at=None,
                )
            ]

    broken_snap = await TodayProjection(
        workspace_id=7,
        user_id=10,
        perms=perms,
        repository=BrokenMailRepo(),
        now=datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc),
    ).snapshot(merged_results=[])
    broken_items = broken_snap["by_key"]["attention"]["items"]
    assert len(broken_items) == 1
    assert broken_items[0]["connect_platform"] == "email"
    broken_html = _render_dashboard(broken_snap, perms=perms)
    assert 'data-source-connect="email"' in broken_html
    assert "Нет известных проблем с подключениями и доставкой." not in broken_html


def test_browser_modal_stay_dirty_prompt_list_click_and_full_page_css():
    playwright = pytest.importorskip("playwright.sync_api")

    env = _templates()
    list_html = env.get_template("web/task_hub.html").render(
        **_common_ctx(),
        section="tasks",
        request=NS(query_params={}, url=NS(path="/web/tasks")),
        page={
            "scope": "mine",
            "status_filter": "open",
            "priority_filter": "",
            "can_team": True,
            "can_manage": True,
            "next_before_id": None,
            "items": [
                {
                    "id": 9,
                    "title": "Проверить отклики по рекламе",
                    "description": "",
                    "status": "todo",
                    "status_label": "К выполнению",
                    "priority": "medium",
                    "priority_label": "Обычный",
                    "visibility_label": "Личная",
                    "href": "/web/tasks/9",
                    "delegable": True,
                    "has_scenario": False,
                    "scenario_name": "",
                    "due_at": None,
                    "due_date": None,
                    "next_run_at": None,
                    "latest_run": None,
                    "version": 3,
                }
            ],
        },
    )
    detail_full_html = env.get_template("web/task_hub_detail.html").render(**_detail_ctx(embedded=False))
    detail_modal_html = env.get_template("web/task_hub_detail.html").render(**_detail_ctx(embedded=True))
    detail_saved_modal_html = detail_modal_html.replace(
        '<p class="task-editor-error" role="alert"></p>',
        '<p class="task-editor-meta" role="status">✓ Изменения сохранены.</p>',
    )
    auto_modal_html = env.get_template("web/task_quick_create.html").render(
        **_common_ctx(),
        section="tasks",
        request=NS(query_params={"embedded": "1", "step": "type"}, url=NS(path="/web/tasks/9/automation")),
        form_values={},
        form_error=None,
        form_notice=None,
        edit_step="type",
        editing_task=NS(id=9, version=3, title="Проверить отклики по рекламе", description="", has_scenario=False),
        compose_editor=False,
        embedded_editor=True,
        editor_query="?embedded=1",
        cancel_href="/web/tasks/9",
        plan_preview=None,
        automation={"platforms": {"vk": "ВКонтакте"}, "sources": [], "scenarios": []},
        selected_sources=set(),
        context=None,
        members=[{"id": 8, "username": "starck"}],
        timezone_name="Europe/Moscow",
        origin=None,
        origin_id=None,
        boundary="cloud",
        thread_id=None,
    )

    confirm_delete_html = env.get_template("web/task_hub_confirm.html").render(
        **_common_ctx(),
        section="tasks",
        request=NS(query_params={"embedded": "1"}, url=NS(path="/web/tasks/9/delete/preview")),
        task_id=9,
        kind="delete",
        heading="Удалить задачу?",
        description="Задача будет скрыта.",
        lines={"Задач в серии": 1},
        action="/web/tasks/9/delete",
        confirmation="tok",
        submit="Удалить задачу",
        delete_scope="occurrence",
        embedded_editor=True,
    )

    static_files = {
        "/static/css/ui.css": ("text/css", ROOT / "app/static/css/ui.css"),
        "/static/css/ui-connectors.css": ("text/css", ROOT / "app/static/css/ui-connectors.css"),
        "/static/css/theme.css": ("text/css", ROOT / "app/static/css/theme.css"),
        "/static/css/shell.css": ("text/css", ROOT / "app/static/css/shell.css"),
        "/static/css/task-list.css": ("text/css", ROOT / "app/static/css/task-list.css"),
        "/static/css/task-editor.css": ("text/css", ROOT / "app/static/css/task-editor.css"),
        "/static/css/task-results.css": ("text/css", ROOT / "app/static/css/task-results.css"),
        "/static/js/task-results-modal.js": ("application/javascript", ROOT / "app/static/js/task-results-modal.js"),
        "/static/css/work-redesign.css": ("text/css", ROOT / "app/static/css/work-redesign.css"),
        "/static/js/shell.js": ("application/javascript", ROOT / "app/static/js/shell.js"),
        "/static/js/task-editor.js": ("application/javascript", ROOT / "app/static/js/task-editor.js"),
        "/static/js/task-editor-dialog.js": ("application/javascript", ROOT / "app/static/js/task-editor-dialog.js"),
        "/static/js/work-redesign.js": ("application/javascript", ROOT / "app/static/js/work-redesign.js"),
    }

    with playwright.sync_playwright() as p:
        browser = p.webkit.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 820})

        def _handle(route):
            url = route.request.url
            if url.endswith("/web/tasks"):
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=list_html)
            elif "/web/tasks/9/results" in url:
                route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body='<div data-task-results-view data-results-task-title="#9: Тест">Результаты</div>',
                )
            elif "/web/tasks/9/edit" in url and route.request.method == "POST":
                route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=(
                        "<script>window.location.replace("
                        '"http://test.local/web/tasks/9?embedded=1&edit=1&saved=1#task-editor-summary"'
                        ");</script>"
                    ),
                )
            elif "/web/tasks/9/delete/preview" in url and route.request.method == "POST":
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=confirm_delete_html)
            elif "/tasks/9/delete" in url and route.request.method == "POST":
                route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=(
                        "<!doctype html><html><body><script>"
                        "if(window.parent!==window){window.parent.postMessage({type:'task-editor-close',refresh:true},window.location.origin);}"
                        "</script></body></html>"
                    ),
                )
            elif "/web/tasks/9/automation" in url:
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=auto_modal_html)
            elif "/web/tasks/9" in url and "embedded=1" in url and "saved=1" in url:
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=detail_saved_modal_html)
            elif "/web/tasks/9" in url and "embedded=1" in url:
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=detail_modal_html)
            elif url.endswith("/web/tasks/9"):
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=detail_full_html)
            else:
                for suffix, (ctype, fpath) in static_files.items():
                    if suffix in url and fpath.exists():
                        route.fulfill(status=200, content_type=ctype, body=fpath.read_text(encoding="utf-8"))
                        return
                route.fulfill(status=200, content_type="text/plain", body="")

        page.route("**/*", _handle)

        # A. Item 6: full container /web/tasks/9 removes card border/bg and expands panel to full parent width
        page.goto("http://test.local/web/tasks/9", wait_until="load")
        metrics = page.evaluate(
            """() => {
                const sc = document.querySelector('.shell-content');
                const scCs = getComputedStyle(sc);
                const detail = document.querySelector('.task-editor--detail');
                const panel = document.querySelector('.task-editor--detail .task-editor--panel');
                const cs = getComputedStyle(panel);
                return {
                    scContentWidth: sc.getBoundingClientRect().width - parseFloat(scCs.paddingLeft) - parseFloat(scCs.paddingRight),
                    detailWidth: detail.getBoundingClientRect().width,
                    panelWidth: panel.getBoundingClientRect().width,
                    borderTop: cs.borderTopWidth,
                    bg: cs.backgroundColor,
                    paddingLeft: cs.paddingLeft
                };
            }"""
        )
        assert abs(metrics["panelWidth"] - metrics["scContentWidth"]) <= 2
        assert abs(metrics["panelWidth"] - metrics["detailWidth"]) <= 2
        assert metrics["borderTop"] == "0px"
        assert metrics["bg"] == "rgba(0, 0, 0, 0)"
        assert metrics["paddingLeft"] == "0px"

        # B. P22-T54 supersedes Item 9: clicking title in /web/tasks opens fullscreen results modal (not editor modal)
        page.goto("http://test.local/web/tasks", wait_until="load")
        page.locator(".task-hub-title").click()
        page.locator("dialog[data-task-results-modal][open]").wait_for(state="visible")
        assert page.locator("dialog[data-unified-editor-dialog][open]").count() == 0
        page.locator("[data-results-modal-close]").click()

        # C. Items 3, 4, 5: open via Действия -> Изменить задачу -> stays in modal on Save, dirty Close prompts, Мастер настройки jumps straight to radio types
        page.goto("http://test.local/web/tasks", wait_until="load")
        page.locator("#task-actions-9-trigger").click()
        page.locator('[data-task-quick-cmd="edit"]').first.click()
        dialog = page.locator("dialog[data-unified-editor-dialog]")
        dialog.wait_for(state="visible")
        iframe = page.frame_locator("dialog[data-unified-editor-dialog] iframe")
        iframe.locator("#task-edit-name").wait_for(state="visible")

        # A clean draft cannot be submitted. Saving an edit stays embedded.
        assert iframe.locator("[data-task-save]").is_disabled()
        iframe.locator("#task-edit-name").fill("Сохранённое изменение")
        iframe.locator("[data-task-save]").click()
        page.wait_for_timeout(200)
        assert dialog.is_visible()
        assert "embedded=1" in page.evaluate(
            "document.querySelector('dialog[data-unified-editor-dialog] iframe').contentWindow.location.href"
        )

        # Edit title -> click Закрыть -> dirty prompt appears -> discard closes modal
        iframe.locator("#task-edit-name").fill("Изменённый черновик")
        iframe.locator("[data-drawer-close]").click()
        prompt = iframe.locator("[data-unsaved-close-prompt]")
        prompt.wait_for(state="visible")
        assert iframe.locator("[data-unsaved-save-close]").is_visible()
        assert iframe.locator("[data-unsaved-discard-close]").is_visible()
        iframe.locator("[data-unsaved-discard-close]").click()
        dialog.wait_for(state="hidden")

        # Re-open modal and click Мастер настройки -> lands directly on type radio choices
        page.locator("#task-actions-9-trigger").click()
        page.locator('[data-task-quick-cmd="edit"]').first.click()
        dialog.wait_for(state="visible")
        iframe.locator('a:has-text("Мастер настройки")').click()
        iframe.locator('input[name="task_type"][value="social"]').wait_for(state="visible")

        # D. Item 7: delete confirmation inside modal (from Управление tab) closes dialog cleanly without trapping /web/tasks in iframe
        page.goto("http://test.local/web/tasks", wait_until="load")
        page.locator("#task-actions-9-trigger").click()
        page.locator('[data-task-quick-cmd="edit"]').first.click()
        dialog.wait_for(state="visible")
        iframe.locator('[data-hub-tab-btn="manage"]').click()
        iframe.locator('form[action^="/web/tasks/9/delete/preview"] button[type="submit"]').click()
        iframe.locator('#confirm-title:has-text("Удалить задачу?")').wait_for(state="visible")
        iframe.locator('form[action^="/web/tasks/9/delete"] button[type="submit"]').click()
        dialog.wait_for(state="hidden")

        browser.close()
