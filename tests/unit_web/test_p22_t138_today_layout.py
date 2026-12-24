"""P22-T138: Today dashboard layout proposal invariants (presentation-only, no DB/network)."""

import os
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup

from app.services.workspace.today_agenda import describe, pack_agenda
from tests.unit_web.test_p20_t07_today_home import _render_dashboard
from tests.unit_web.test_p22_t132_agenda import NOW, task

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def _render_state(
    *,
    include_overdue=True,
    include_decisions=True,
    include_completed=False,
    include_in_progress=False,
    include_paused=False,
    include_snoozed=False,
    include_vk_warning=False,
    unavailable_sections=(),
    extra_attention=(),
):
    def row(task_id, title, **fields):
        attrs = task(**fields)
        item = describe(attrs, attrs, NOW)
        return {
            **item,
            "id": task_id,
            "item_key": f"plan:task:7:{task_id}",
            "title": title,
            "href": f"/web/tasks/{task_id}",
            "stale_or_unavailable": False,
            "actor_state": None,
            "time_label": "10:00",
            "summary": "",
            "is_done": False,
            "can_complete": not item["recurring"] and not item["is_paused"],
            "can_delegate": task_id == 7,
        }

    rows = [
        row(
            7,
            "Согласовать тираж",
            due_date=date(2026, 12, 20),
            priority="high",
            status="in_progress" if include_in_progress else "todo",
            visibility="shared" if include_in_progress else "private",
        )
    ]
    if include_overdue:
        rows.append(row(3, "Просроченный счёт", due_date=date(2026, 12, 19), priority="high"))
    if include_completed:
        done = row(4, "Отправить макет", due_date=date(2026, 12, 20))
        done.update(is_done=True, task_status="done", can_complete=False, can_reopen=True, time_label="09:15")
        rows.append(done)
    if include_paused:
        rows.append(row(5, "Подождать правки от клиента", due_date=date(2026, 12, 22), paused_at=NOW))
    if include_snoozed:
        rows.append(row(6, "Отложенная задача", due_date=date(2026, 12, 20), priority="medium"))
    states = {"plan:task:7:6": {"state": "snoozed"}} if include_snoozed else {}
    ag = pack_agenda(rows, states)

    plan_status = "unavailable" if "today_plan" in unavailable_sections else "ok"
    reply_status = "unavailable" if "awaiting_reply" in unavailable_sections else "ok"
    decision_status = "denied" if "decisions" in unavailable_sections else "ok"
    att_status = "unavailable" if "attention" in unavailable_sections else "ok"

    decisions = (
        [
            {
                "item_key": "decision:8",
                "origin_label": "Результат агента · social.legacy",
                "title": "Отправить дайджест",
                "href": "/web/commands/8",
                "summary": "Рабочий чат студии",
                "approve_url": "/web/commands/8/approve",
                "reject_url": "/web/commands/8/reject",
                "payload_hash": "hash-8",
                "stale_or_unavailable": False,
                "actor_state": None,
            },
            {
                "item_key": "decision:9",
                "origin_label": "Результат агента · mail",
                "title": "Отправить ответ клиенту",
                "href": "/web/commands/9",
                "summary": "Почта клиента",
                "approve_url": "/web/commands/9/approve",
                "reject_url": "/web/commands/9/reject",
                "payload_hash": "hash-9",
                "stale_or_unavailable": False,
                "actor_state": None,
            },
        ]
        if include_decisions and decision_status == "ok"
        else []
    )

    att_items = (
        [
            {
                "item_key": "conn:personal:vk",
                "kind": "personal_connection",
                "platform": "vk",
                "connect_platform": "vk",
                "connect_state": "renew",
                "connect_title": "ВКонтакте",
                "service_label": "ВКонтакте",
                "title": "ВКонтакте · требуется обновление доступа",
                "summary": "Сбор приостановлен",
                "href": "/web/settings?tab=connections",
                "action_label": "Войти в VK заново",
                "action_icon": "refresh",
                "stale_or_unavailable": True,
                "actor_state": None,
            }
        ]
        if include_vk_warning and att_status == "ok"
        else []
    )
    warnings = (
        [
            {
                "label": "ВКонтакте · требуется обновление доступа",
                "href": "#today-attention",
                "item_key": "conn:personal:vk",
            }
        ]
        if include_vk_warning and att_status == "ok"
        else []
    )

    att_items += list(extra_attention)
    warnings += [
        {"label": item["title"], "href": "#today-attention", "item_key": item["item_key"]}
        for item in extra_attention
        if item["kind"] == "workspace_connection"
    ]
    snapshot = {
        "workspace_id": 7,
        "user_id": 10,
        "scope": "mine",
        "include_dismissed": False,
        "by_key": {
            "brief": {"status": "ok", "brief": {"status": "ok", "time_label": "11:42", "warnings": warnings}},
            "today_plan": {
                "status": plan_status,
                "reason": "Не удалось загрузить план на сегодня." if plan_status != "ok" else "",
                "items": [] if plan_status != "ok" else ag["today"],
                "hidden_count": 0,
                "meta": {"agenda": ag} if plan_status == "ok" else {},
            },
            "needs_action": {
                "status": "ok",
                "meta": {
                    "replies_status": "unavailable" if "awaiting_reply_partial" in unavailable_sections else "ok",
                    "replies_reason": "Часть ответов недоступна",
                },
            },
            "awaiting_reply": {
                "title": "Ждут ответа",
                "status": reply_status,
                "reason": "Переписка временно недоступна" if reply_status != "ok" else "",
                "items": [],
            },
            "decisions": {
                "title": "Ждут решения",
                "status": decision_status,
                "reason": "Нет доступа к согласованиям" if decision_status != "ok" else "",
                "items": decisions,
            },
            "attention": {
                "status": att_status,
                "reason": "Проверки недоступны" if att_status != "ok" else "",
                "items": att_items,
            },
        },
    }
    return _render_dashboard(
        snapshot,
        personal_feed={
            "status": "ok",
            "window_label": "За последние 24 часа",
            "has_older": False,
            "items": [],
        },
    )


def test_single_primary_cta_and_theme_safe_markup():
    template_src = (ROOT / "app/web/templates/web/dashboard.html").read_text(encoding="utf-8")
    assert "<style>" not in template_src
    assert "Мой план на день" not in template_src
    assert "{% block page_context %}{% if today_date_label" in template_src
    shell_css = (ROOT / "app/static/css/shell.css").read_text(encoding="utf-8")
    assert "font-size: 1.05rem;" not in shell_css
    assert "font-size: 1.375rem;" in shell_css

    html = _render_state(
        include_overdue=True,
        include_decisions=True,
        include_completed=True,
        include_in_progress=True,
        include_paused=True,
        include_snoozed=True,
        include_vk_warning=True,
    )
    dom = BeautifulSoup(html, "html.parser")

    # Unified single-column morning briefing (no vertical split or boxed KPI tiles).
    brief_sec = dom.select_one('[data-today-section="brief"]')
    assert brief_sec is not None
    assert brief_sec.select_one(".today-hero-grid") is None
    assert brief_sec.select_one(".today-pulse-grid") is None
    signals = brief_sec.select(".today-brief-signal")
    assert len(signals) >= 3
    brief_text = brief_sec.get_text(" ", strip=True)
    assert "Просроченный счёт" in brief_text
    assert "Отправить дайджест" in brief_text
    assert "Согласовать тираж" in brief_text

    # Brief omits duplicate connection warning pills; warnings live in #today-attention right sidebar.
    assert dom.select_one('[data-today-section="brief"] .today-brief-warnings') is None
    assert dom.select_one('#today-attention [data-source-connect="vk"]') is not None

    # Single visible solid primary CTA on screen ("Перейти в чат").
    visible_primaries = [el for el in dom.select(".ui-button-primary") if el.find_parent("dialog") is None]
    assert len(visible_primaries) == 1
    assert "Перейти в чат" in visible_primaries[0].get_text()

    # Decision rows live in the main container, omit origin_label/Открыть/Скрыть, and expose snooze popover.
    decision_sec = dom.select_one(".today-decisions-slot #today-decisions")
    assert decision_sec is not None
    assert decision_sec.find_parent("aside") is None
    decision_row = decision_sec.select_one(".today-decision-row")
    assert decision_row is not None
    assert "social.legacy" not in decision_row.get_text()
    assert "Открыть →" not in decision_row.get_text()
    assert decision_row.select_one('button[name="operation"][value="dismiss"]') is None
    decision_btns = dom.select('[data-today-section="decisions"] [data-today-decision-review]')
    assert len(decision_btns) == 2
    assert all("ui-button-soft" in (btn.get("class") or []) for btn in decision_btns)
    snooze_menu = decision_row.select_one(".today-snooze-menu")
    assert snooze_menu is not None
    snooze_labels = [btn.get_text(strip=True) for btn in snooze_menu.select("button.today-snooze-option")]
    assert snooze_labels == ["На 1 час", "На 4 часа", "На 8 часов", "До завтра"]
    assert snooze_menu.select_one('input[name="snooze_preset"][value="tomorrow"]') is not None

    # Attention ("Подключения и доставка") lives inside the right sidebar.
    assert dom.select_one("[data-today-sidebar] #today-attention") is not None

    # Open and same-day closed canonical tasks use interactive circular choice checkboxes.
    cb = dom.select_one('input[type="checkbox"][data-today-complete="7"]')
    assert cb is not None and cb.find_next_sibling(class_="sc-choice-circle") is not None
    title_link = dom.select_one('[data-today-item="plan:task:7:7"] a.today-row-title')
    assert title_link is not None and title_link["href"] == "/web/tasks/7/results"
    assert title_link["data-task-results-open"] == "/web/tasks/7/results"
    manage_link = dom.select_one('[data-today-item="plan:task:7:7"] a[data-today-manage="7"]')
    assert manage_link is not None and manage_link["href"] == "/web/tasks/7?tab=manage"
    done_cb = dom.select_one('[data-agenda-group="completed"] input[type="checkbox"][checked][data-today-reopen="4"]')
    assert done_cb is not None and not done_cb.has_attr("disabled")
    assert done_cb.find_next_sibling(class_="sc-choice-circle") is not None

    # Scope tabs removed; team tasks display a compact icon marker; status/priority chips omitted on non-overdue rows.
    assert dom.select_one("[data-today-scope-switch]") is None
    team_marker = dom.select_one('[data-today-item="plan:task:7:7"] [data-today-task-team]')
    assert team_marker is not None and team_marker.get("aria-label") == "Командная задача"
    assert team_marker.select_one("svg.today-visibility-icon") is not None
    assert dom.select_one('[data-today-task-status="in_progress"]') is None
    completed_details = dom.select_one("details.today-completed")
    assert completed_details is not None and completed_details.has_attr("open")

    # Minimal plan groups plus the restore-only hidden group render in the borderless plan.
    plan = dom.select_one('[data-today-section="today_plan"]')
    assert "ui-card" not in (plan.get("class") or [])
    assert [g["data-agenda-group"] for g in plan.select("[data-agenda-group]")] == [
        "overdue",
        "today",
        "completed",
        "snoozed",
    ]
    hidden_snoozed = plan.select_one('[data-today-hidden-tasks="snoozed"] [data-agenda-group="snoozed"]')
    assert hidden_snoozed is not None and "Отложенная задача" in hidden_snoozed.get_text()
    assert hidden_snoozed.select_one('button[name="operation"][value="restore"]') is not None
    assert not hidden_snoozed.select(
        'button[name="operation"][value="snooze"], button[name="operation"][value="dismiss"]'
    )
    # A task-level pause alone is not a personal disposition and gets no restore action.
    assert plan.select_one('[data-today-item="plan:task:7:5"]') is None
    assert "Вернуть: Подождать правки от клиента" not in plan.get_text()

    # Unified borderless X close button on right sidebars across templates.
    sidebar_close = dom.select_one("[data-today-sidebar-close]")
    assert sidebar_close is not None and "ui-sidebar-close" in (sidebar_close.get("class") or [])
    for tpl in (
        "app/web/templates/web/dashboard.html",
        "app/web/templates/web/_task_methodology_sidebar.html",
        "app/web/templates/web/_task_tab_context.html",
        "app/web/templates/web/task_hub_detail.html",
        "app/web/templates/web/scenario_wizard.html",
        "app/web/templates/web/_empty_services_sidebar.html",
    ):
        src = (ROOT / tpl).read_text(encoding="utf-8")
        assert "ui-sidebar-close" in src, f"Missing ui-sidebar-close in {tpl}"
        assert "sidebar-collapse" not in src, f"Leftover sidebar-collapse in {tpl}"
    sidebar_js = (ROOT / "app/static/js/task-methodology-sidebar.js").read_text(encoding="utf-8")
    assert ".ui-sidebar-close" in sidebar_js
    assert ".task-methodology-close" not in sidebar_js

    # No hardcoded amber Tailwind colors; unavailable plan renders calm plain note (no warning box).
    degraded_html = _render_state(
        unavailable_sections=("today_plan", "awaiting_reply", "awaiting_reply_partial", "decisions", "attention")
    )
    for bad in ("bg-amber-", "border-amber-", "text-amber-", "dark:bg-amber-"):
        assert bad not in degraded_html
    degraded_dom = BeautifulSoup(degraded_html, "html.parser")
    plan_note = degraded_dom.select_one('[data-today-section-unavailable="today_plan"]')
    assert plan_note is not None
    assert "ui-callout--warning" not in (plan_note.get("class") or [])
    assert "Не удалось загрузить план на сегодня." not in plan_note.get_text()
    assert not degraded_dom.select(".today-brief-signal")


def test_unified_plan_and_conditional_right_sidebar():
    busy = BeautifulSoup(
        _render_state(include_overdue=True, include_decisions=True, include_vk_warning=True), "html.parser"
    )
    plan = busy.select_one('[data-today-section="today_plan"]')
    assert [g["data-agenda-group"] for g in plan.select("[data-agenda-group]")] == ["overdue", "today"]
    assert not plan.select('[data-agenda-group="current"], [data-agenda-group="snoozed"]')
    sidebar = busy.select_one("[data-today-sidebar]")
    assert sidebar is not None and not sidebar.has_attr("hidden")
    assert sidebar["data-has-content"] == "1"
    assert sidebar.select_one("#today-attention") is not None
    assert sidebar.select_one("#today-decisions") is None

    # When neither Replies nor Connections has anything to display, right sidebar stays hidden even if Decisions exist.
    calm = BeautifulSoup(
        _render_state(include_overdue=False, include_decisions=True, include_vk_warning=False), "html.parser"
    )
    calm_plan = calm.select_one('[data-today-section="today_plan"]')
    assert [g["data-agenda-group"] for g in calm_plan.select("[data-agenda-group]")] == ["today"]
    calm_sidebar = calm.select_one("[data-today-sidebar]")
    assert calm_sidebar is not None and calm_sidebar.has_attr("hidden")
    assert calm_sidebar["data-has-content"] == "0"
    assert calm.select_one(".today-decisions-slot #today-decisions") is not None


@pytest.mark.parametrize("width,theme", [(1440, "light"), (1440, "dark"), (390, "light"), (390, "dark")])
def test_chromium_layout_checkbox_confirm_and_sidebar_placement(width, theme):
    from playwright.sync_api import expect, sync_playwright

    doc = (
        _render_state(
            include_overdue=True,
            include_decisions=True,
            include_completed=True,
            include_in_progress=True,
            include_paused=True,
            include_vk_warning=True,
        )
        .replace(
            "<html>",
            f'<html lang="ru" data-theme="{theme}" class="{theme}"><head>'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            + "".join(
                f'<link rel="stylesheet" href="/static/css/{asset}.css">'
                for asset in ("theme", "ui", "shell", "work-redesign", "today-agenda")
            )
            + '<script defer src="/static/js/shell.js"></script><script defer src="/static/js/today-actions.js"></script></head><body class="ui-shell" data-shell-section="dashboard">',
        )
        .replace("</html>", "</body></html>")
    )

    def serve(route):
        u = urlsplit(route.request.url)
        if u.netloc != "today.invalid":
            return route.abort()
        if u.path.startswith("/static/"):
            asset = ROOT / "app" / u.path.lstrip("/")
            return route.fulfill(path=asset) if asset.exists() else route.fulfill(status=404)
        return route.fulfill(content_type="text/html; charset=utf-8", body=doc)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": width, "height": 900}, color_scheme=theme, has_touch=width < 500)
        page.route("**/*", serve)
        page.goto("https://today.invalid/web/")

        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert overflow <= 1, f"Horizontal overflow {overflow}px at {width}/{theme}"

        overdue_box = page.locator('[data-agenda-group="overdue"]').bounding_box()
        today_box = page.locator('[data-agenda-group="today"]').bounding_box()
        completed_box = page.locator('[data-agenda-group="completed"]').bounding_box()
        assert overdue_box and today_box and completed_box
        assert overdue_box["y"] < today_box["y"] < completed_box["y"]

        # "Мой план" container and nested plan blocks have no borders.
        for sel in (
            '[data-today-section="today_plan"]',
            '[data-agenda-group="overdue"]',
            '[data-agenda-group="today"]',
            ".today-completed",
        ):
            bw = page.locator(sel).evaluate(
                "el => { const s = getComputedStyle(el); return [s.borderTopWidth, s.borderRightWidth, s.borderBottomWidth, s.borderLeftWidth]; }"
            )
            assert bw == ["0px", "0px", "0px", "0px"], f"Unexpected border on {sel}: {bw}"

        # Desktop places sidebar (with Attention) on the right and Decisions in main column below My Plan.
        plan_box = page.locator('[data-today-section="today_plan"]').bounding_box()
        decisions_box = page.locator("#today-decisions").bounding_box()
        sidebar_box = page.locator("[data-today-sidebar]").bounding_box()
        assert plan_box and decisions_box and sidebar_box
        assert decisions_box["y"] >= plan_box["y"] + plan_box["height"] - 1
        if width >= 1024:
            assert sidebar_box["x"] >= plan_box["x"] + plan_box["width"] - 1
            assert sidebar_box["x"] >= decisions_box["x"] + decisions_box["width"] - 1
            # Sidebar close button renders borderless medium X.
            close_style = page.locator("[data-today-sidebar-close]").evaluate(
                "el => { const s = getComputedStyle(el); const svg = el.querySelector('svg'); const r = svg.getBoundingClientRect(); return {bt: s.borderTopWidth, br: s.borderRightWidth, bb: s.borderBottomWidth, bl: s.borderLeftWidth, bg: s.backgroundColor, w: r.width}; }"
            )
            assert [close_style["bt"], close_style["br"], close_style["bb"], close_style["bl"]] == [
                "0px",
                "0px",
                "0px",
                "0px",
            ]
            assert 18 <= close_style["w"] <= 22
        else:
            assert sidebar_box["y"] >= decisions_box["y"] + decisions_box["height"] - 1

        # Clicking open task checkbox opens completion dialog without prematurely checking the box.
        cb = page.locator('input[type="checkbox"][data-today-complete="3"]')
        cb.click()
        dlg = page.locator("#today-complete-dialog")
        expect(dlg).to_be_visible()
        expect(dlg.locator("#today-complete-title")).to_have_text("Закрыть задачу?")
        assert not cb.is_checked()
        dlg.get_by_role("button", name="Отмена").click()
        expect(dlg).not_to_be_visible()
        assert not cb.is_checked()
        expect(cb).to_be_focused()

        # Clicking completed-today task checkbox opens reopen dialog without prematurely unchecking the box.
        reopen_cb = page.locator('input[type="checkbox"][data-today-reopen="4"]')
        reopen_cb.click()
        expect(dlg).to_be_visible()
        expect(dlg.locator("#today-complete-title")).to_have_text("Открыть задачу снова?")
        expect(dlg.locator("[data-today-complete-form]")).to_have_attribute("action", "/web/tasks/4/reopen")
        assert reopen_cb.is_checked()
        dlg.get_by_role("button", name="Отмена").click()
        expect(dlg).not_to_be_visible()
        assert reopen_cb.is_checked()
        expect(reopen_cb).to_be_focused()

        # Custom snooze popover in Decisions opens and lists 1h / 4h / 8h / tomorrow.
        snooze_trigger = page.locator("#today-decisions .today-snooze-trigger").first
        snooze_menu = page.locator("#today-decisions .today-snooze-menu").first
        expect(snooze_menu).to_be_hidden()
        snooze_trigger.click()
        expect(snooze_menu).to_be_visible()
        expect(snooze_menu.locator(".today-snooze-option")).to_have_count(4)
        page.keyboard.press("Escape")
        expect(snooze_menu).to_be_hidden()

        # Connection card stays compact, lead aligns to top, action sits on a new line aligned left.
        row_box = page.locator('[data-today-section="attention"] .today-connection-row').first.bounding_box()
        lead_box = page.locator('[data-today-section="attention"] .today-connection-lead').first.bounding_box()
        btn_box = page.locator('[data-today-section="attention"] .today-connection-btn').first.bounding_box()
        assert row_box and lead_box and btn_box
        assert row_box["height"] < 170, f"Connection card too tall: {row_box['height']}px"
        assert lead_box["y"] - row_box["y"] <= 20, f"Lead vertically offset: {lead_box['y'] - row_box['y']}px"
        assert btn_box["y"] >= lead_box["y"] + lead_box["height"] - 1
        assert btn_box["x"] <= lead_box["x"] + 2

        # Opening a decision card exposes primary approve CTA inside modal.
        page.locator("[data-today-decision-review]").first.click()
        dec_dlg = page.locator("#today-decision-dialog")
        expect(dec_dlg).to_be_visible()
        expect(dec_dlg.locator("[data-decision-approve-form] .ui-button-primary")).to_be_visible()
        page.keyboard.press("Escape")
        expect(dec_dlg).not_to_be_visible()
        browser.close()


@pytest.mark.parametrize(
    ("entry", "outcome", "width"),
    [
        ("attention", "recovered", 1440),
        ("attention", "recovered", 390),
        ("attention", "cancel", 390),
        ("attention", "still_stale", 1440),
        ("attention", "unavailable", 1440),
        ("attention", "context_changed", 1440),
    ],
)
def test_vk_today_reconciliation_updates_only_the_verified_personal_warning(entry, outcome, width):
    from playwright.sync_api import expect, sync_playwright

    from tests.unit_web.test_p22_t110_source_connections import card
    from tests.unit_web.test_today_connections_and_empty_states import _templates

    workspace = {
        "item_key": "attention:ws_conn:7:19",
        "kind": "workspace_connection",
        "platform": "vk",
        "connect_platform": "vk",
        "title": "Рабочее подключение VK всё ещё требует внимания",
        "summary": "Другой доступ",
        "href": "/settings?tab=connections",
        "stale_or_unavailable": True,
    }
    digest = {
        "item_key": "attention:digest_delivery:7:20",
        "kind": "digest_delivery",
        "title": "Доставка дайджеста #20",
        "summary": "Ошибка доставки",
        "href": "/digests#delivery",
        "stale_or_unavailable": True,
        "actor_state": None,
    }
    initial = _render_state(include_vk_warning=True, extra_attention=(workspace, digest))
    fresh = _render_state(
        include_vk_warning=outcome == "still_stale",
        unavailable_sections=("attention",) if outcome == "unavailable" else (),
        extra_attention=(workspace, digest) if outcome not in ("unavailable", "context_changed") else (),
    )
    if outcome == "still_stale":
        fresh = fresh.replace("conn:personal:vk", "conn:personal:vk:renewal_unverified")
    if outcome == "context_changed":
        fresh = fresh.replace('data-workspace-id="7"', 'data-workspace-id="8"')

    # Import the real shell icon macro before including the exact shared connector dialog.
    connector_template = _templates().from_string(
        '{% from "web/_macros.html" import icon %}{% include "web/_source_connect_dialog.html" %}'
    )
    page_html = initial.replace(
        "<html>",
        '<html lang="ru"><head><meta name="viewport" content="width=device-width,initial-scale=1">'
        + "".join(
            f'<link rel="stylesheet" href="/static/css/{asset}.css">'
            for asset in ("theme", "ui", "ui-connectors", "shell", "work-redesign", "today-agenda", "sources-dialog")
        )
        + "".join(
            f'<script defer src="/static/js/{asset}.js"></script>'
            for asset in ("shell", "source-connect", "today-actions")
        )
        + '</head><body class="ui-shell"><main id="page-content" tabindex="-1">',
    ).replace("</html>", "</main>" + connector_template.render() + "</body></html>")
    reads, transport, posts = [], [], []
    url = "https://today.invalid/web/?scope=mine&show_dismissed=1"

    def serve(route):
        request = route.request
        parts = urlsplit(request.url)
        if parts.netloc != "today.invalid":
            return route.abort()
        if request.method != "GET":
            posts.append(parts.path)
            return route.abort()
        if request.url == url:
            if request.is_navigation_request():
                return route.fulfill(content_type="text/html", body=page_html)
            reads.append(route)
            return None
        if parts.path == "/web/settings" and request.headers.get("x-source-connect") == "vk":
            transport.append(request.url)
            state = "renew" if outcome == "cancel" else "connected"
            return route.fulfill(content_type="text/html", body=card("vk", state))
        asset = ROOT / "app" / parts.path.lstrip("/")
        if parts.path.startswith("/static/") and asset.is_file():
            return route.fulfill(path=asset)
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.route("**/*", serve)
        page.goto(url)
        page.evaluate(
            """(cancelled) => {
                window.authorizeSourceVK = async (_url, _anchor, status) => {
                    status.textContent = cancelled ? 'Вход отменён' : 'Доступ проверяется';
                    return !cancelled;
                };
            }""",
            outcome == "cancel",
        )
        summary = page.locator('[data-today-section="brief"] [data-today-personal-vk-open]')
        attention = page.locator("#today-attention")
        row = attention.locator("[data-today-personal-vk]")
        launcher = summary if entry == "brief" else row.locator("[data-today-personal-vk-open]")
        dlg = page.locator("#source-connect-dialog")
        decision = page.locator('[data-today-item="decision:8"]')
        digest_row = attention.locator('[data-today-item="attention:digest_delivery:7:20"]')
        other_vk = attention.locator('[data-today-item="attention:ws_conn:7:19"]')
        decision.evaluate("node => node.dataset.testUnchanged = 'yes'")
        digest_row.evaluate("node => node.dataset.testUnchanged = 'yes'")
        other_vk.evaluate("node => node.dataset.testUnchanged = 'yes'")
        expect(attention.locator(".today-count")).to_have_text("3")
        if outcome == "cancel":
            launcher.click()
            expect(dlg.get_by_role("alert")).to_contain_text("Вход отменён")
        else:
            with page.expect_request(lambda req: req.url == url and not req.is_navigation_request()):
                launcher.click()
            expect(dlg.locator(".source-connect-success")).to_be_visible()
        expect(summary).to_have_count(0)
        expect(row).to_have_count(1)

        # Close while the authoritative Today refresh is pending.
        page.keyboard.press("Escape")
        expect(dlg).to_be_hidden()
        expect(launcher).to_be_focused()
        if outcome != "cancel":
            assert len(reads) == 1
            with page.expect_response(lambda response: response.url == url):
                reads[0].fulfill(content_type="text/html", body=fresh)
        else:
            assert not reads

        if outcome == "recovered":
            expect(summary).to_have_count(0)
            expect(row).to_have_count(0)
            expect(attention.locator(".today-count")).to_have_text("2")
            expect(attention).to_be_focused()
        else:
            expect(summary).to_have_count(0)
            expect(row).to_have_count(1)
            expect(attention.locator(".today-count")).to_have_text("3")
        for node in (decision, digest_row, other_vk):
            expect(node).to_have_attribute("data-test-unchanged", "yes")
        assert len(transport) == 1
        assert not posts
        expect(page).to_have_url(url)
        browser.close()


@pytest.mark.asyncio
async def test_reopen_same_day_and_guards(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from app.services.planner.canonical_tasks import CanonicalTaskService
    from app.services.planner.tasks import PlannerConflict

    now = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)  # 13:00 MSK
    svc = CanonicalTaskService()

    class _StubSession:
        def __init__(self, scalar_values=()):
            self._vals = list(scalar_values)
            self.flushed = False

        async def scalar(self, _stmt):
            return self._vals.pop(0) if self._vals else None

        async def flush(self):
            self.flushed = True

    def make_row(**overrides):
        base = dict(
            id=42,
            tenant_id=7,
            owner_user_id=10,
            assignee_id=10,
            status="done",
            version=3,
            recurrence=None,
            recurrence_source="planner",
            timezone="Europe/Moscow",
            completed_at=now - timedelta(hours=1),
        )
        return SimpleNamespace(**(base | overrides))

    async def fake_actor(_session, _action, **_kw):
        return (7, 10, "owner")

    async def fake_project(rows, _session, _identity):
        return rows

    monkeypatch.setattr(svc, "action_actor", fake_actor)
    monkeypatch.setattr(svc, "project_for_actor", fake_project)

    # Same-day non-recurring done task reopens cleanly.
    row = make_row()

    async def get_row(_session, _tid, _ident, **_kw):
        return row

    monkeypatch.setattr(svc, "_task", get_row)
    sess = _StubSession([None, None])
    res = await svc.reopen(42, 3, tz_name="Europe/Moscow", now=now, session=sess)
    assert res.status == "todo"
    assert res.completed_at is None
    assert res.version == 4
    assert sess.flushed

    # Stale version fails with PlannerConflict.
    row = make_row(version=5)
    with pytest.raises(PlannerConflict, match="stale_version"):
        await svc.reopen(42, 3, tz_name="Europe/Moscow", now=now, session=_StubSession([None, None]))

    # Previous local day fails with reopen_window_expired.
    row = make_row(completed_at=datetime(2026, 12, 22, 20, 59, tzinfo=timezone.utc))  # 23:59 MSK yesterday
    with pytest.raises(PlannerConflict, match="reopen_window_expired"):
        await svc.reopen(42, 3, tz_name="Europe/Moscow", now=now, session=_StubSession([None, None]))

    # Recurring task cannot be reopened.
    row = make_row(recurrence="FREQ=DAILY")
    with pytest.raises(PlannerConflict, match="recurring_task_cannot_reopen"):
        await svc.reopen(42, 3, tz_name="Europe/Moscow", now=now, session=_StubSession([None, None]))

    # Task with spawned successor cannot be reopened.
    row = make_row()
    with pytest.raises(PlannerConflict, match="recurring_task_cannot_reopen"):
        await svc.reopen(42, 3, tz_name="Europe/Moscow", now=now, session=_StubSession([None, 99]))


@pytest.mark.asyncio
async def test_today_item_state_snooze_tomorrow_preset(monkeypatch):
    import json
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from app.web import dashboard as dash_mod

    monkeypatch.setattr("app.web.deps.ensure_csrf", lambda _req, _tok: True)

    class _FakeReq:
        def __init__(self):
            self.state = SimpleNamespace(
                web_user=SimpleNamespace(id=10, is_active=True),
                tenant_id=7,
                tenant=SimpleNamespace(timezone="Europe/Moscow"),
            )
            self.session = {}
            self.headers = {"accept": "application/json"}

        async def form(self):
            return {
                "_csrf": "ok",
                "item_key": "decision:action:7:8",
                "operation": "snooze",
                "snooze_preset": "tomorrow",
            }

    resp = await dash_mod.today_item_state(_FakeReq())
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["ok"] is True
    assert body["item_state"]["state"] == "snoozed"
    until = datetime.fromisoformat(body["item_state"]["until_iso"]).astimezone(ZoneInfo("Europe/Moscow"))
    now_msk = datetime.now(timezone.utc).astimezone(ZoneInfo("Europe/Moscow"))
    assert until.date() > now_msk.date()
    assert until.hour in (8, 9)


@pytest.mark.asyncio
async def test_task_hub_reopen_route_csrf_and_status_codes(monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.services.planner.canonical_tasks import task_service as canonical_tasks
    from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
    from app.web import task_surface

    class _FakeReq:
        def __init__(self, csrf_token="ok"):
            self._csrf = csrf_token
            self.state = SimpleNamespace(tenant=SimpleNamespace(timezone="Europe/Moscow"))
            self.session = {}
            self.query_params = {}
            self.headers = {}

        async def form(self):
            return {"_csrf": self._csrf, "expected_version": "3"}

    # Missing/invalid CSRF fails with 403 before touching service.
    def reject_csrf(_req, _form):
        raise HTTPException(403, "Invalid CSRF")

    monkeypatch.setattr(task_surface, "_form_checked", reject_csrf)
    with pytest.raises(HTTPException) as exc:
        await task_surface.task_hub_reopen(_FakeReq("bad"), task_id=42, expected_version=3)
    assert exc.value.status_code == 403

    # Valid CSRF: check error status mappings (403, 404, 409) and 303 redirect.
    monkeypatch.setattr(task_surface, "_form_checked", lambda _req, _form: None)
    flashes = []
    monkeypatch.setattr(task_surface, "add_flash", lambda _req, level, msg: flashes.append((level, msg)))

    for err, expected_status in (
        (PermissionError("denied"), 403),
        (PlannerUnavailable("missing"), 404),
        (PlannerConflict("reopen_window_expired"), 409),
        (ValueError("bad"), 409),
    ):

        async def fail_reopen(*_args, _err=err, **_kwargs):
            raise _err

        monkeypatch.setattr(canonical_tasks, "reopen", fail_reopen)
        with pytest.raises(HTTPException) as exc:
            await task_surface.task_hub_reopen(_FakeReq(), task_id=42, expected_version=3)
        assert exc.value.status_code == expected_status

    calls = []

    async def ok_reopen(task_id, expected_version, *, tz_name=None):
        calls.append((task_id, expected_version, tz_name))
        return SimpleNamespace(id=task_id, version=expected_version + 1)

    monkeypatch.setattr(canonical_tasks, "reopen", ok_reopen)
    resp = await task_surface.task_hub_reopen(_FakeReq(), task_id=42, expected_version=3)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/web/tasks/42")
    assert calls == [(42, 3, "Europe/Moscow")]
    assert flashes and flashes[-1][0] == "success"
