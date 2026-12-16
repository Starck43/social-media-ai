"""Focused tests for P22-T41: task editing UX, custom pill listboxes, Управление tab, pause card, co-assignees, and schedule/scenario flows."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, quote

import httpx
import pytest
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, StrictUndefined

ROOT = Path(__file__).resolve().parents[2]
__source_only__ = True


def _templates():
    env = Environment(
        loader=ChoiceLoader([FileSystemLoader(ROOT / "app/web/templates")]),
        undefined=StrictUndefined,
        autoescape=True,
    )
    env.filters["ui_label"] = str
    env.filters["urlencode"] = lambda value: quote(str(value), safe="")
    env.filters["human_dt"] = lambda value, tz=None: (
        f"{value:%d.%m %H:%M}" if hasattr(value, "strftime") else str(value)
    )
    env.globals["static_v"] = lambda path: f"/static/{path}"
    env.globals["url_for"] = lambda _name, path="": f"/static/{path}"
    return env


def _common_ctx():
    from tests.unit_web.test_p22_t40_task_ux_and_today_connections import _common_ctx as shell_context

    return {
        **{key: value for key, value in shell_context().items() if key not in {"current_actor_id", "can_assist"}},
        "user": NS(id=8, username="starck", role=NS(name="owner", label="Owner"), has_admin_access=lambda: False),
        "tenant": NS(id=1, name="Workspace", timezone="Europe/Moscow"),
        "perms": NS(
            can=lambda *_a: True,
            can_manage_workspace=lambda *_a: False,
            is_owner=True,
            workspace_role="owner",
            can_open_chat=False,
        ),
        "tabs": (("tasks", "Задачи", "/web/tasks"),),
        "active_tab": "tasks",
        "mobile_nav": [],
        "section": "tasks",
        "csrf": "test-csrf",
        "request": NS(query_params={}),
        "flashes": [],
    }


def _detail_ctx(*, has_scenario: bool = False, paused: bool = False, title: str = "Проверить отклики"):
    task_actions = [
        {"reference": "edit", "label": "Редактировать"},
        {"reference": "close", "label": "Закрыть", "confirmation_required": True},
        {"reference": "delete", "label": "Удалить", "confirmation_required": True},
        {
            "reference": "open_task_chat",
            "label": "Поручить агенту",
            "conversation": "task:9",
            "href": "/web/chat?conversation=task:9",
        },
    ]
    if has_scenario:
        task_actions.append({"reference": "run", "label": "Запустить", "revision": 2})
        task_actions.append({"reference": "schedule", "label": "Расписание", "revision": 2, "enabled": True})
    plan_values = (
        {
            "task_type": "social",
            "platform": "vk",
            "source_ids": [12],
            "queries": "отклики\nремонт",
            "queries_match": "any",
            "city": "Москва",
            "city_id": 1,
            "window_type": "rolling",
            "rolling_days": 7,
            "scenario_id": 4,
            "digest": "no",
            "cron_expr": "0 9 * * *",
            "schedule_timezone": "Europe/Moscow",
        }
        if has_scenario
        else {}
    )
    return {
        **_common_ctx(),
        "embedded_editor": False,
        "can_manage": True,
        "setup_saved": False,
        "digest_link": None,
        "automation": {
            "platforms": {"vk": "ВКонтакте", "telegram": "Telegram"},
            "sources": [{"id": 12, "name": "Сообщество VK", "platform": "vk", "query_anchor": False}],
            "scenarios": [(4, "Обзор отзывов")],
            "can_create_scenario": False,
            "can_digest": False,
        },
        "task": {
            "id": 9,
            "title": title,
            "description": "Собрать обращения за неделю",
            "status": "todo",
            "status_label": "Ожидает",
            "priority": "medium",
            "priority_label": "Обычный",
            "visibility": "shared",
            "visibility_label": "Для команды",
            "can_share": True,
            "version": 3,
            "recurrence": None,
            "timezone": "Europe/Moscow",
            "due_at": None,
            "due_date": None,
            "due_input": "",
            "due_time_input": "",
            "assignee_id": 8,
            "has_scenario": has_scenario,
            "scenario_name": "Обзор отзывов" if has_scenario else "",
            "task_type_label": "Мониторинг соцсетей" if has_scenario else "Выполнить вручную",
            "platform_label": "ВКонтакте" if has_scenario else "",
            "source_names": ["Сообщество VK"] if has_scenario else [],
            "plan_values": plan_values,
            "paused_at": datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc) if paused else None,
            "paused_by_user_id": 8 if paused else None,
            "paused_by_username": "starck" if paused else "",
            "pause_comment": "Ждём ответ заказчика" if paused else "",
            "trigger": (
                {"enabled": True, "cron": "0 9 * * *", "timezone": "Europe/Moscow", "revision": 2}
                if has_scenario
                else None
            ),
            "participants": [{"user_id": 11, "username": "elena", "role": "collaborator"}],
        },
        "actions": {"actions": task_actions, "pending_decisions": [], "latest_run": None},
        "receipts": [],
        "members": [{"id": 8, "username": "starck"}, {"id": 11, "username": "elena"}, {"id": 12, "username": "igor"}],
    }


def test_p22_t41_pills_header_tabs_manage_content_and_scenario_display():
    env = _templates()

    # 1. Existing task without scenario
    html = env.get_template("web/task_hub_detail.html").render(**_detail_ctx(has_scenario=False, paused=True))
    assert '<h1 id="page-heading">#9: Проверить отклики</h1>' in html
    assert 'class="task-drawer-id"' not in html

    # P22-T47: status follows lifecycle actions; priority and visibility remain editable.
    assert 'data-pill-field="status"' not in html and "task-hub-status" in html
    assert 'data-pill-field="priority"' in html and "task-hub-priority" in html
    assert 'data-pill-field="visibility"' in html and "task-hub-visibility" in html
    assert 'role="listbox"' in html

    # Tabs: Управление, Редактировать, Чат с агентом; unconfigured open task shows setup choice block
    assert 'data-hub-tab-btn="manage"' in html
    assert 'data-hub-tab-btn="edit"' in html
    assert "Чат с агентом" in html
    assert 'href="/web/chat?conversation=task:9"' in html
    assert "data-setup-choice-block" in html
    assert "Поручить агенту" in html

    # Управление tab content & actions & pause comment messaging placeholder
    manage_pane = html.split('data-hub-tab-pane="manage"', 1)[1].split('data-hub-tab-pane="edit"', 1)[0]
    for expected in (
        "Срок",
        "Не задан",
        "Запуск",
        "Автоматическое выполнение не настроено",
        "Последний запуск",
        "Запусков не было",
        "Ждут моего решения",
        "Решений не требуется.",
        "Результаты и история запусков",
        "Запусков ещё не было.",
        "Перенести задачу на завтра",
        "Приостановить задачу",
        "Возобновить задачу",
        "Завершить задачу",
        "Удалить задачу",
        "Ждём ответ заказчика",
        "starck",
        "data-task-messaging-placeholder",
    ):
        assert expected in manage_pane

    # Edit form: Дата завершения (optional), co-assignees, status wording Ожидает, no schedule block without scenario
    edit_pane = html.split('data-hub-tab-pane="edit"', 1)[1]
    assert "Дата завершения" in edit_pane
    assert "Дата срока" not in edit_pane
    assert "К выполнению" not in html
    assert "Ожидает" in html
    assert 'name="collaborator_ids"' in edit_pane
    assert "task-schedule-builder" not in edit_pane

    # 2. Existing task WITH scenario replaces generic box with Task type, Platform, search fields, and legacy schedule block
    html_sc = env.get_template("web/task_hub_detail.html").render(**_detail_ctx(has_scenario=True))
    edit_sc = html_sc.split('data-hub-tab-pane="edit"', 1)[1]
    assert "Тип задачи" in edit_sc and "Мониторинг соцсетей" in edit_sc
    assert "Платформа" in edit_sc and "ВКонтакте" in edit_sc
    assert 'name="queries"' in edit_sc and "отклики\nремонт" in edit_sc
    assert 'name="city"' in edit_sc and 'value="Москва"' in edit_sc
    assert "task-schedule-builder" in edit_sc
    # Concise preset labels (changed 2026-12-06 with the shared schedule builder).
    assert "Ежедневно 09:00" in edit_sc and "Еженедельно (Пн)" in edit_sc and "Каждые 6 ч" in edit_sc
    assert "Выполнить сейчас" in html_sc

    # 3. setup_saved=True offers 3 options: Return to editing, Close, Run
    ctx_saved = _detail_ctx(has_scenario=True)
    ctx_saved["setup_saved"] = True
    html_saved = env.get_template("web/task_hub_detail.html").render(**ctx_saved)
    assert "Вернуться к редактированию" in html_saved
    assert "Закрыть" in html_saved
    assert "Запустить" in html_saved

    # 4. New task keeps Поручить агенту, Дата завершения, Workspace Owner default & co-assignees
    create_html = env.get_template("web/task_quick_create.html").render(
        **_common_ctx(),
        form_values={},
        automation={
            "platforms": {"vk": "ВКонтакте"},
            "sources": [],
            "scenarios": [],
            "can_digest": False,
            "can_create_scenario": False,
        },
        selected_sources=set(),
        context=None,
        members=[{"id": 8, "username": "starck"}, {"id": 11, "username": "elena"}],
        current_actor_id=8,
        can_assist=True,
        timezone_name="Europe/Moscow",
        origin=None,
        origin_id=None,
        boundary="cloud",
        thread_id=None,
    )
    assert "Поручить агенту" in create_html
    assert "Дата завершения" in create_html
    assert "Дата срока" not in create_html
    assert 'name="collaborator_ids"' in create_html
    assert 'role="listbox"' in create_html
    assert "Ожидает" in create_html
    assert "К выполнению" not in create_html


@pytest.mark.asyncio
async def test_p22_t41_field_and_pause_endpoints(monkeypatch):
    from fastapi import FastAPI
    from starlette.middleware.sessions import SessionMiddleware

    from app.services.planner import canonical_tasks as ct_mod
    from app.services.workspace import task_hub as hub_mod
    from app.web import deps as deps_mod
    from app.web import task_surface

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret")
    app.state.csrf_manager = NS(verify_token=lambda token: token == "ok", generate_token=lambda: "ok")
    app.include_router(task_surface.router, prefix="/web")

    monkeypatch.setattr(deps_mod, "ensure_csrf", lambda *_a, **_k: True)
    monkeypatch.setattr(task_surface, "ensure_csrf", lambda *_a, **_k: True)
    monkeypatch.setattr(task_surface, "add_flash", lambda *_a, **_k: None)

    recorded = {}

    async def _fake_update(task_id, change):
        recorded["update"] = (task_id, change)
        return NS(id=task_id, version=change.expected_version + 1)

    async def _fake_pause(task_id, *, expected_version, comment, pause_schedule=True):
        recorded["pause"] = (task_id, expected_version, comment, pause_schedule)
        return NS(id=task_id, version=expected_version + 1)

    monkeypatch.setattr(ct_mod.task_service, "update", _fake_update)
    monkeypatch.setattr(hub_mod, "pause_task", _fake_pause)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test.local") as client:
        res_field = await client.post(
            "/web/tasks/9/field",
            data={"_csrf": "ok", "field": "priority", "value": "high", "expected_version": "3"},
        )
        assert res_field.status_code == 200
        assert res_field.json() == {"ok": True, "version": 4, "field": "priority", "value": "high", "label": "Высокий"}
        assert recorded["update"][0] == 9 and recorded["update"][1].priority == "high"

        res_bad = await client.post(
            "/web/tasks/9/field",
            data={"_csrf": "ok", "field": "status", "value": "done", "expected_version": "3"},
        )
        assert res_bad.status_code == 422

        res_pause = await client.post(
            "/web/tasks/9/pause",
            data={
                "_csrf": "ok",
                "expected_version": "4",
                "comment": "Ожидаем правки",
                "pause_schedule": "yes",
                "embedded": "1",
            },
            follow_redirects=False,
        )
        assert res_pause.status_code == 303
        assert res_pause.headers["location"] == "/web/tasks/9?embedded=1&tab=manage&saved=1"
        assert recorded["pause"] == (9, 4, "Ожидаем правки", True)


def test_p22_t41_browser_listbox_pills_pause_card_and_schedule_gating():
    from playwright.sync_api import expect, sync_playwright

    env = _templates()
    field_calls: list[dict] = []
    pause_calls: list[dict] = []
    state = {"paused": False, "priority": "medium", "version": 3}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            if self.path.startswith("/static/"):
                rel = self.path.split("?", 1)[0].removeprefix("/static/")
                target = ROOT / "app/static" / rel
                if not target.is_file():
                    self.send_response(404)
                    self.end_headers()
                    return
                ctype = "text/css; charset=utf-8" if rel.endswith(".css") else "application/javascript; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.end_headers()
                self.wfile.write(target.read_bytes())
                return

            if self.path.startswith("/web/tasks/9"):
                ctx = _detail_ctx(has_scenario=False, paused=state["paused"])
                ctx["task"]["priority"] = state["priority"]
                ctx["task"]["version"] = state["version"]
                ctx["request"] = NS(query_params={"embedded": "1"} if "embedded=1" in self.path else {})
                ctx["embedded_editor"] = "embedded=1" in self.path
                body = env.get_template("web/task_hub_detail.html").render(**ctx).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path.startswith("/web/tasks/new"):
                body = (
                    env.get_template("web/task_quick_create.html")
                    .render(
                        **_common_ctx(),
                        form_values={},
                        automation={
                            "platforms": {"vk": "ВКонтакте"},
                            "sources": [{"id": 12, "name": "VK Источник", "platform": "vk", "query_anchor": False}],
                            "scenarios": [(4, "Обзор отзывов")],
                            "can_digest": False,
                            "can_create_scenario": False,
                        },
                        selected_sources=set(),
                        context=None,
                        members=[{"id": 8, "username": "starck"}, {"id": 11, "username": "elena"}],
                        current_actor_id=8,
                        can_assist=True,
                        timezone_name="Europe/Moscow",
                        origin=None,
                        origin_id=None,
                        boundary="cloud",
                        thread_id=None,
                    )
                    .encode("utf-8")
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8")
            parsed = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
            if self.path == "/web/tasks/9/field":
                field_calls.append(parsed)
                if parsed.get("value") == "low":
                    self.send_response(409)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":"conflict"}')
                    return
                state["priority"] = parsed.get("value", state["priority"])
                state["version"] += 1
                payload = (
                    f'{{"ok":true,"version":{state["version"]},"field":"{parsed.get("field")}","value":"{state["priority"]}"}}'
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
                return
            if self.path.startswith("/web/tasks/9/pause"):
                pause_calls.append(parsed)
                state["paused"] = True
                state["version"] += 1
                self.send_response(303)
                self.send_header("Location", "/web/tasks/9?tab=manage&saved=1")
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as p:
            browser = p.webkit.launch()
            page = browser.new_page()

            # 1. Detail page: click Priority pill custom listbox -> updates label & persists via /field
            page.goto(f"http://127.0.0.1:{port}/web/tasks/9", wait_until="load")
            assert page.locator("#page-heading").text_content() == "#9: Проверить отклики"
            page.locator("#task-pill-priority-trigger").click()
            page.locator('#task-pill-priority-popover [data-popover-option="high"]').click()
            page.wait_for_timeout(150)
            assert field_calls and field_calls[0]["value"] == "high"
            assert "Высокий приоритет" in page.locator("#task-pill-priority-trigger").text_content()

            # A rejected save restores the persisted pill and exposes the failure.
            page.locator("#task-pill-priority-trigger").click()
            page.locator('#task-pill-priority-popover [data-popover-option="low"]').click()
            expect(page.locator("[data-pill-error]")).to_be_visible()
            expect(page.locator("#task-pill-priority-trigger")).to_contain_text("Высокий приоритет")
            assert page.locator('[data-pill-input="priority"]').input_value() == "high"

            # 2. Inline pause card in Управление tab submits comment & shows pause entry
            page.locator("[data-pause-toggle]").click()
            page.locator("#task-pause-comment").fill("Ждём ответ заказчика")
            page.locator('#task-pause-card button[type="submit"]').click()
            page.wait_for_load_state("load")
            assert pause_calls and pause_calls[0]["comment"] == "Ждём ответ заказчика"
            assert page.locator("[data-pause-entry]").is_visible()

            # 3. Wizard schedule gating: without scenario, step="scenario" hides "Далее" and shows submit preview
            page.goto(f"http://127.0.0.1:{port}/web/tasks/new", wait_until="load")
            expect(page.locator("[data-create-pill-field]")).to_have_count(0)
            for name in ("priority", "visibility", "status"):
                expect(page.locator(f'form [name="{name}"]')).to_have_count(1)
            page.locator("#create-priority-trigger").click()
            page.locator('#create-priority-popover [data-popover-option="high"]').click()
            assert page.locator('form [name="priority"]').input_value() == "high"
            page.locator("#create-priority-trigger").click()
            page.locator('#create-priority-popover [data-popover-option="low"]').click()
            expect(page.locator("#create-priority-trigger")).to_contain_text("Низкий")
            assert page.locator('form [name="priority"]').input_value() == "low"
            page.locator("#create-visibility-trigger").click()
            page.locator('#create-visibility-popover [data-popover-option="shared"]').click()
            assert page.locator('form [name="visibility"]').input_value() == "shared"
            page.locator("#create-status-trigger").click()
            page.locator('#create-status-popover [data-popover-option="in_progress"]').click()
            assert page.locator('form [name="status"]').input_value() == "in_progress"
            page.get_by_role("button", name="Мастер настройки", exact=True).click()
            page.locator('input[name="task_type"][value="social"]').check()
            page.locator('[data-task-step="type"] [data-task-next]').click()
            page.locator('input[name="platforms"][value="vk"]').check()
            page.locator('[data-task-step="platform"] [data-task-next]').click()
            page.locator('input[name="source_ids"][value="12"]').check()
            page.locator('[data-task-step="sources"] [data-task-next]').click()
            page.locator('input[name="start_date"]').fill("2026-04-01")
            page.locator('[data-task-step="period"] [data-task-next]').click()
            # Collect-only tasks (no scenario) can still proceed to schedule step
            assert page.locator('[data-task-step="scenario"] [data-task-next]').is_visible()
            assert page.locator("[data-no-scenario-note]").is_visible()

            # Selecting a scenario hides the collect-only note and leads to schedule step
            page.locator("#wizard-scenario-trigger").click()
            page.locator('#wizard-scenario-popover [data-popover-option="4"]').click()
            assert page.locator("[data-no-scenario-note]").is_hidden()
            page.locator('[data-task-step="scenario"] [data-task-next]').click()
            assert page.locator('[data-task-step="schedule"]').is_visible()

            browser.close()
    finally:
        server.shutdown()
        server.server_close()
