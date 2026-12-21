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
    include_vk_warning=False,
    unavailable_sections=(),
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
            "can_complete": not item["recurring"],
            "can_delegate": task_id == 7,
        }

    rows = [row(7, "Согласовать тираж", due_date=date(2026, 12, 20), priority="high")]
    if include_overdue:
        rows.append(row(3, "Просроченный счёт", due_date=date(2026, 12, 19), priority="high"))
    if include_completed:
        done = row(4, "Отправить макет", due_date=date(2026, 12, 20))
        done.update(is_done=True, can_complete=False, time_label="09:15")
        rows.append(done)
    ag = pack_agenda(rows, {})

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

    html = _render_state(include_overdue=True, include_decisions=True, include_completed=True, include_vk_warning=True)
    dom = BeautifulSoup(html, "html.parser")

    # Brief VK warning launches the source-connect dialog directly (like /sources sidebar).
    vk_warn = dom.select_one('[data-today-section="brief"] a.today-brief-warn[data-source-connect="vk"]')
    assert vk_warn is not None
    assert vk_warn["data-dialog-open"] == "source-connect-dialog"
    assert vk_warn["data-service-state"] == "renew"

    # Single visible solid primary CTA on screen ("Перейти в чат").
    visible_primaries = [el for el in dom.select(".ui-button-primary") if el.find_parent("dialog") is None]
    assert len(visible_primaries) == 1
    assert "Перейти в чат" in visible_primaries[0].get_text()

    # Decision cards omit noisy origin_label kicker and use soft buttons.
    decision_card = dom.select_one('[data-today-section="decisions"] .today-decision-card')
    assert decision_card is not None
    assert "social.legacy" not in decision_card.get_text()
    decision_btns = dom.select('[data-today-section="decisions"] [data-today-decision-review]')
    assert len(decision_btns) == 2
    assert all("ui-button-soft" in (btn.get("class") or []) for btn in decision_btns)

    # Open canonical tasks use circular choice checkboxes and link to the Manage tab.
    cb = dom.select_one('input[type="checkbox"][data-today-complete="7"]')
    assert cb is not None and cb.find_next_sibling(class_="sc-choice-circle") is not None
    title_link = dom.select_one('[data-today-item="plan:task:7:7"] a.today-row-title')
    assert title_link is not None and title_link["href"] == "/web/tasks/7?tab=manage"
    done_cb = dom.select_one('[data-agenda-group="completed"] input[type="checkbox"][checked][disabled]')
    assert done_cb is not None and done_cb.find_next_sibling(class_="sc-choice-circle") is not None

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
    assert not degraded_dom.select(".today-pulse-tile")


def test_unified_plan_and_conditional_right_sidebar():
    busy = BeautifulSoup(_render_state(include_overdue=True, include_decisions=True), "html.parser")
    plan = busy.select_one('[data-today-section="today_plan"]')
    assert [g["data-agenda-group"] for g in plan.select("[data-agenda-group]")] == ["overdue", "today"]
    assert not plan.select('[data-agenda-group="current"], [data-agenda-group="snoozed"]')
    sidebar = busy.select_one("[data-today-sidebar]")
    assert sidebar is not None and not sidebar.has_attr("hidden")
    assert sidebar["data-has-content"] == "1"

    # When neither Replies nor Decisions has anything to display, right sidebar stays hidden.
    calm = BeautifulSoup(_render_state(include_overdue=False, include_decisions=False), "html.parser")
    calm_plan = calm.select_one('[data-today-section="today_plan"]')
    assert [g["data-agenda-group"] for g in calm_plan.select("[data-agenda-group]")] == ["today"]
    calm_sidebar = calm.select_one("[data-today-sidebar]")
    assert calm_sidebar is not None and calm_sidebar.has_attr("hidden")
    assert calm_sidebar["data-has-content"] == "0"


@pytest.mark.parametrize("width,theme", [(1440, "light"), (1440, "dark"), (390, "light"), (390, "dark")])
def test_chromium_layout_checkbox_confirm_and_sidebar_placement(width, theme):
    from playwright.sync_api import expect, sync_playwright

    doc = (
        _render_state(include_overdue=True, include_decisions=True, include_completed=True, include_vk_warning=True)
        .replace(
            "<html>",
            f'<html lang="ru" data-theme="{theme}" class="{theme}"><head>'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            + "".join(
                f'<link rel="stylesheet" href="/static/css/{asset}.css">'
                for asset in ("theme", "ui", "shell", "work-redesign", "today-agenda")
            )
            + '<script defer src="/static/js/today-actions.js"></script></head><body class="ui-shell" data-shell-section="dashboard">',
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
        assert overdue_box and today_box and overdue_box["y"] < today_box["y"]

        # Desktop places sidebar on the right; narrow screens place it below My Plan.
        plan_box = page.locator('[data-today-section="today_plan"]').bounding_box()
        sidebar_box = page.locator("[data-today-sidebar]").bounding_box()
        assert plan_box and sidebar_box
        if width >= 1024:
            assert sidebar_box["x"] >= plan_box["x"] + plan_box["width"] - 1
        else:
            assert sidebar_box["y"] >= plan_box["y"] + plan_box["height"] - 1

        # Clicking checkbox opens confirmation dialog without prematurely checking the box.
        cb = page.locator('input[type="checkbox"][data-today-complete="3"]')
        cb.click()
        dlg = page.locator("#today-complete-dialog")
        expect(dlg).to_be_visible()
        assert not cb.is_checked()
        dlg.get_by_role("button", name="Отмена").click()
        expect(dlg).not_to_be_visible()
        assert not cb.is_checked()
        expect(cb).to_be_focused()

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
