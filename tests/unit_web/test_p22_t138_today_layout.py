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


def _render_state(*, include_overdue=True, include_decisions=True, unavailable_sections=()):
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
    ag = pack_agenda(rows, {})

    plan_status = "unavailable" if "today_plan" in unavailable_sections else "ok"
    reply_status = "unavailable" if "awaiting_reply" in unavailable_sections else "ok"
    decision_status = "denied" if "decisions" in unavailable_sections else "ok"
    att_status = "unavailable" if "attention" in unavailable_sections else "ok"

    decisions = (
        [
            {
                "item_key": "decision:8",
                "origin_label": "Агент · Рассылка",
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
                "origin_label": "Агент · Почта",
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

    snapshot = {
        "workspace_id": 7,
        "user_id": 10,
        "scope": "mine",
        "include_dismissed": False,
        "by_key": {
            "brief": {"status": "ok", "brief": {"status": "ok", "time_label": "11:42", "warnings": []}},
            "today_plan": {
                "status": plan_status,
                "reason": "План временно недоступен" if plan_status != "ok" else "",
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
                "items": [],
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

    html = _render_state(include_overdue=True, include_decisions=True)
    dom = BeautifulSoup(html, "html.parser")

    # Outside closed <dialog> elements, only the single primary CTA ("Перейти в чат") uses ui-button-primary.
    visible_primaries = [el for el in dom.select(".ui-button-primary") if el.find_parent("dialog") is None]
    assert len(visible_primaries) == 1
    assert "Перейти в чат" in visible_primaries[0].get_text()
    # Repeated decision cards use soft buttons, never competing solid primaries.
    decision_btns = dom.select('[data-today-section="decisions"] [data-today-decision-review]')
    assert len(decision_btns) == 2
    assert all("ui-button-soft" in (btn.get("class") or []) for btn in decision_btns)
    assert all("ui-button-primary" not in (btn.get("class") or []) for btn in decision_btns)

    # No hardcoded amber Tailwind color classes even when partial/unavailable callouts render.
    degraded_html = _render_state(
        unavailable_sections=("today_plan", "awaiting_reply", "awaiting_reply_partial", "decisions", "attention")
    )
    for bad in ("bg-amber-", "border-amber-", "text-amber-", "dark:bg-amber-"):
        assert bad not in degraded_html
    degraded_dom = BeautifulSoup(degraded_html, "html.parser")
    assert degraded_dom.select(".ui-callout--warning")
    # Unreadable sections never fabricate zero pulse counters.
    assert not degraded_dom.select(".today-pulse-tile")


def test_unified_plan_elevates_overdue_and_omits_empty_clutter_groups():
    busy = BeautifulSoup(_render_state(include_overdue=True), "html.parser")
    plan = busy.select_one('[data-today-section="today_plan"]')
    assert plan is not None
    groups = [g["data-agenda-group"] for g in plan.select("[data-agenda-group]")]
    assert groups == ["overdue", "today"]
    assert not plan.select('[data-agenda-group="current"], [data-agenda-group="snoozed"]')

    calm = BeautifulSoup(_render_state(include_overdue=False, include_decisions=False), "html.parser")
    calm_plan = calm.select_one('[data-today-section="today_plan"]')
    assert [g["data-agenda-group"] for g in calm_plan.select("[data-agenda-group]")] == ["today"]
    assert not calm.select('[data-agenda-group="overdue"]')


@pytest.mark.parametrize("width,theme", [(1440, "light"), (1440, "dark"), (390, "light"), (390, "dark")])
def test_chromium_layout_no_overflow_and_decision_dialog_primary(width, theme):
    from playwright.sync_api import expect, sync_playwright

    doc = (
        _render_state(include_overdue=True, include_decisions=True)
        .replace(
            "<html>",
            f'<html lang="ru" data-theme="{theme}" class="{theme}"><head>'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            + "".join(
                f'<link rel="stylesheet" href="/static/css/{asset}.css">'
                for asset in ("theme", "ui", "shell", "work-redesign", "today-agenda")
            )
            + '<script defer src="/static/js/today-actions.js"></script></head><body class="ui-shell">',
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

        # Opening a decision card exposes the single primary approval button inside the modal.
        page.locator("[data-today-decision-review]").first.click()
        dlg = page.locator("#today-decision-dialog")
        expect(dlg).to_be_visible()
        expect(dlg.locator("[data-decision-approve-form] .ui-button-primary")).to_be_visible()
        page.keyboard.press("Escape")
        expect(dlg).not_to_be_visible()
        browser.close()
