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
    import json

    suggestions = json.loads(agent_btn["data-context-suggestions"])
    assert any(item.get("label") == "Мониторинг соцсетей" for item in suggestions)
    assert dom.select_one("[data-unified-editor-dialog]") is not None

    # Inside task creation, step "type" offers "Подключить источники" opening right sidebar reusing _sources_connect_panel.html.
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
    connect_btn = editor_dom.select_one('[data-task-step="type"] [data-task-type-connect-sources]')
    assert connect_btn is not None
    assert connect_btn["data-dialog-open"] == "context-panel"
    assert "Подключить источники" in connect_btn.get_text(strip=True)
    right_panel = editor_dom.select_one("dialog#context-panel.shell-right-panel")
    assert right_panel is not None
    assert right_panel.select_one(".source-services") is not None
    assert "Группа ВК" in right_panel.get_text()


# ── AC 3 & AC 5: Last workspace persistence across logout/login + 24h CSRF ──


@pytest.mark.asyncio
async def test_last_workspace_survives_logout_relogin_and_csrf_matches_24h_session(monkeypatch):
    import httpx
    from starlette.applications import Starlette
    from starlette.middleware.sessions import SessionMiddleware
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    from app.admin.csrf import CSRFTokenManager
    from app.main import create_application
    from app.web import auth as auth_mod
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

    # 3. Full middleware + logout + login cycle restores the exact last active workspace and clears stale flashes.
    fake_user = NS(id=42, username="starck", is_active=True, role=None)
    memberships = [
        NS(tenant_id=101, is_active=True, role=NS(codename="owner"), is_owner=True),
        NS(tenant_id=202, is_active=True, role=NS(codename="owner"), is_owner=True),
    ]
    tenants_map = {
        101: NS(id=101, name="test", timezone="Europe/Moscow"),
        202: NS(id=202, name="work", timezone="Europe/Moscow"),
    }

    monkeypatch.setattr(
        TenantUIMiddleware,
        "_resolve_user",
        staticmethod(lambda r: _async_val(fake_user if r.session.get("token") else None)),
    )
    monkeypatch.setattr(
        "app.web.middleware.TenantUserManager.web_memberships", lambda _self, _uid: _async_val(memberships)
    )
    monkeypatch.setattr("app.web.middleware.TenantUserManager.member_grants", lambda _self, _m: _async_val(frozenset()))
    monkeypatch.setattr("app.web.middleware.tenants.get", lambda **_kw: _async_val(tenants_map.get(_kw.get("id"))))
    monkeypatch.setattr(auth_mod, "guard_login", lambda *_a: _async_val(None))
    monkeypatch.setattr(auth_mod, "clear_login_failures", lambda *_a: _async_val(None))
    monkeypatch.setattr(auth_mod, "authenticate", lambda *_a: _async_val(fake_user))
    monkeypatch.setattr(auth_mod, "create_tokens_pair", lambda subject: {"access_token": f"jwt-{subject}"})

    async def current_ws(request):
        flashes = request.session.pop("_flashes", [])
        return PlainTextResponse(
            f"ws={request.state.tenant_id};flashes={len(flashes)};csrf={request.app.state.csrf_manager.generate_token()}",
            headers={"Cache-Control": "no-store"},
        )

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
            Route("/web/", current_ws, methods=["GET"]),
            Route("/workspaces/select", select_workspace_route, methods=["POST"]),
            Route("/web/logout", logout_route, methods=["POST"]),
            Route("/web/login", login_route, methods=["POST"]),
        ]
    )
    mini.state.csrf_manager = CSRFTokenManager(secret_key="test-secret-p22-t141", expire_minutes=60 * 24)
    mini.add_middleware(TenantUIMiddleware)
    mini.add_middleware(SessionMiddleware, secret_key="test-secret-p22-t141", https_only=False)

    # Seed an already-active session in workspace 202 ("work") WITHOUT any initial web_last_workspace cookie.
    async def seed_work_session(request):
        request.session["token"] = "jwt-42"
        request.session["app_tenant_id"] = 202
        request.session["_flashes"] = [{"kind": "error", "text": "Сессия истекла, попробуйте ещё раз"}]
        return PlainTextResponse(request.app.state.csrf_manager.generate_token())

    mini.router.routes.append(Route("/api/seed", seed_work_session, methods=["GET"]))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mini), base_url="http://localhost") as client:
        csrf_tok = (await client.get("/api/seed")).text
        # Visiting /web/ in workspace 202 automatically syncs the persistent web_last_workspace cookie.
        home1 = await client.get("/web/")
        assert home1.status_code == 200 and home1.text.startswith("ws=202;")
        assert client.cookies.get(COOKIE) == "42:202"

        # Logout preserves workspace 202 in cookie and clears session token & flashes.
        out = await client.post("/web/logout", data={"_csrf": csrf_tok})
        assert out.status_code == 302 and out.headers["cache-control"] == "no-store"
        assert client.cookies.get(COOKIE) == "42:202"

        # Fresh login restores workspace 202 ("work"), NOT workspace 101 ("test"), with zero stale error flashes.
        csrf_login = mini.state.csrf_manager.generate_token()
        logged_in = await client.post(
            "/web/login",
            data={"username": "starck", "password": "pw", "_csrf": csrf_login, "next": "/web/"},
        )
        assert logged_in.status_code == 302 and logged_in.headers["cache-control"] == "no-store"
        home2 = await client.get("/web/")
        assert home2.text.startswith("ws=202;flashes=0;")

        # Workspace switch succeeds cleanly with Cache-Control: no-store and updates preference to 101 ("test").
        fresh_csrf = home2.text.split("csrf=", 1)[1]
        sw = await client.post("/workspaces/select", data={"tenant_id": "101", "_csrf": fresh_csrf})
        assert sw.status_code == 302 and sw.headers["cache-control"] == "no-store"
        home3 = await client.get("/web/")
        assert home3.text.startswith("ws=101;flashes=0;")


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
    assert "Доступ предоставлен · Менеджер" in ws_text

    current = dom.select_one('.shell-workspace-current[aria-current="true"]')
    assert current is not None
    assert current.select_one(".shell-workspace-active-mark svg") is not None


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

    # AC 8: Minimal /tasks-inspired cards — no #ID, no "В работе", no "Критический приоритет", no "Скрыть"/"Отложить".
    plan_text = plan.get_text(" ", strip=True)
    for unwanted in ("#21", "#17", "#1", "#22", "В работе", "Критический приоритет", "Закрыта сегодня"):
        assert unwanted not in plan_text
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
            return route.fulfill(
                content_type="text/html; charset=utf-8",
                body="<html><body><main id='page-content'>Карточка управления</main></body></html>",
            )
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
