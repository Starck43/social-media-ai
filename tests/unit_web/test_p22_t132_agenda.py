"""Real Today markup / interaction and small schedule/permission boundary fixtures (no DB / transport)."""

import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup

from app.services.workspace.today_agenda import describe, pack_agenda
from app.services.workspace.today_task_state import canonical_key, state_entry
from tests.unit_web.test_p20_t07_today_home import _render_dashboard

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone(timedelta(hours=3)))


def task(**fields):
    defaults = dict(status="todo", priority="medium", canonical_task=True, version=2, may_complete=True)
    return SimpleNamespace(**(defaults | fields))


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        ({"due_at": datetime(2026, 12, 20, 8, 59, tzinfo=timezone.utc)}, "overdue"),
        ({"due_date": date(2026, 12, 20)}, "today"),
        ({"due_at": datetime(2026, 12, 20, 22, tzinfo=timezone.utc)}, "current"),
        ({"due_date": date(2026, 12, 19)}, "overdue"),
        ({"due_date": date(2026, 12, 19), "trigger_exists": True, "trigger_enabled": True}, None),
        ({"trigger_exists": True, "trigger_enabled": False}, None),
        ({"trigger_exists": True, "trigger_enabled": True, "trigger_next": NOW + timedelta(hours=1)}, "today"),
        ({"recurrence": "FREQ=DAILY;UNTIL=20261219", "due_date": date(2026, 12, 18)}, None),
        ({"recurrence": "FREQ=DAILY;COUNT=3", "occurrence_index": 3, "due_date": date(2026, 12, 18)}, None),
        ({"recurrence": "FREQ=DAILY", "due_date": date(2026, 12, 19)}, "current"),
        ({"paused_at": NOW, "due_date": date(2026, 12, 19)}, "snoozed"),
        ({"status": "done", "trigger_exists": True, "trigger_enabled": True}, None),
        ({"status": "cancelled"}, None),
    ],
)
def test_time_boundaries(attributes, expected):
    row = task(**attributes)
    val = describe(row, row, NOW)
    assert (val["agenda_bucket"] if val else None) == expected


def test_due_priority_snooze_and_last_real_run():
    items = []
    for id, p, due in [
        (10, "low", NOW + timedelta(minutes=1)),
        (11, "high", NOW + timedelta(minutes=10)),
        (12, "high", NOW + timedelta(minutes=3)),
    ]:
        t = task(priority=p, due_at=due)
        items.append({"item_key": str(id), "id": id, **describe(t, t, NOW)})
    assert [r["id"] for r in pack_agenda(items, {})["today"]] == [12, 11, 10]
    grouped = pack_agenda(items, {"12": {"state": "snoozed"}, "10": {"state": "dismissed"}})
    assert [r["id"] for r in grouped["snoozed"]] == [12] and [r["id"] for r in grouped["today"]] == [11]
    t = task(trigger_exists=True, trigger_enabled=True, last_run_status="failed", trigger_next=NOW + timedelta(days=2))
    flags = describe(t, t, NOW)
    assert flags["last_run_label"] == "Ошибка" and flags["next_run_label"] == "22.12, 12:00" and flags["recurring"]


def test_personal_state_is_not_task_close_or_result_read():
    meta = {"snoozed_until": NOW + timedelta(hours=4), "dismissed": False, "seen_at": NOW}
    assert state_entry(meta, now=NOW)["state"] == "snoozed"
    assert state_entry(meta, now=NOW + timedelta(hours=5))["state"] == "seen"
    assert canonical_key("plan:task:7:10", 7) == 10
    with pytest.raises(PermissionError):
        canonical_key("plan:task:8:10", 7)


def rendered(*, readonly=False, draft_flags=None):
    def row(id, title, **fields):
        attrs = task(**fields)
        item = describe(attrs, attrs, NOW)
        return {
            **item,
            "id": id,
            "item_key": f"plan:task:7:{id}",
            "title": title,
            "href": f"/web/tasks/{id}",
            "stale_or_unavailable": False,
            "actor_state": None,
            "time_label": "12:30",
            "summary": "",
            "is_done": False,
            "can_complete": not readonly,
            "can_delegate": id == 5 and not readonly,
        }

    rows = [
        row(3, "Просроченный счёт", due_date=date(2026, 12, 19), **(draft_flags or {})),
        row(
            5,
            "Ежедневный отчёт",
            trigger_exists=True,
            trigger_enabled=True,
            trigger_next=NOW + timedelta(hours=1),
            last_run_status="failed",
        ),
        row(6, "Перезаказать образец"),
    ]
    ag = pack_agenda(rows, {"plan:task:7:6": {"state": "snoozed"}})
    snapshot = {
        "workspace_id": 7,
        "user_id": 10,
        "scope": "mine",
        "include_dismissed": False,
        "by_key": {
            "brief": {"brief": {"status": "ok", "headline": "Ваше пространство", "warnings": []}},
            "today_plan": {
                "title": "План на сегодня",
                "items": rows[:1],
                "status": "ok",
                "meta": {"agenda": ag},
                "reason": None,
            },
            "decisions": {"title": "Ждут решения", "items": [], "status": "ok"},
            "awaiting_reply": {"title": "Ждут ответа", "items": [], "status": "ok"},
        },
    }
    return _render_dashboard(
        snapshot,
        task_state_unknown=False,
        feed_older=False,
        personal_feed={
            "status": "ok",
            "window_label": "За последние 24 часа",
            "has_older": True,
            "items": [
                {
                    "workspace_id": 7,
                    "workspace_label": "Личное",
                    "task_id": 5,
                    "title": "Ежедневный отчёт",
                    "origin_label": "По расписанию",
                    "run_id": 99,
                    "finished_at": NOW,
                    "href": "/web/tasks/5/results",
                },
                {
                    "workspace_id": 8,
                    "workspace_label": "Студия",
                    "task_id": 22,
                    "title": "Замер зала",
                    "origin_label": "Вручную",
                    "run_id": 55,
                    "finished_at": NOW,
                    "href": None,
                },
            ],
        },
        other_priority={
            "items": [
                {"workspace_id": 8, "workspace_label": "Студия", "task_id": 25, "title": "Согласовать ТЗ", "late": True}
            ]
        },
    )


def test_markup_groups_rechecked_cross_workspace_and_no_implicit_actions():
    dom = BeautifulSoup(rendered(), "html.parser")
    assert dom.select_one('[data-today-section="recent_results"]').find_parent(attrs={"data-today-section": "brief"})
    assert len(dom.select("[data-home-results]")) == 1 and "Собрано за последние 24 часа" not in dom.get_text()
    assert dom.select_one('.today-cols-rail [data-today-section="awaiting_reply"]') and dom.select_one(
        '.today-cols-rail [data-today-section="decisions"]'
    )
    assert dom.select_one('[data-agenda-group="overdue"] [data-today-item="plan:task:7:3"]')
    assert dom.select_one('[data-agenda-group="today"] [data-today-delegate]')["href"] == "/web/tasks/5?tab=agent"
    assert not dom.select('[data-fresh-run="55"] a[href*="tasks/22"]')
    assert (
        "Все результаты задачи"
        in dom.select_one('[data-fresh-run="55"] form[action="/web/today/tasks/8/22/open"]').get_text()
    )
    assert dom.select_one('[data-fresh-run="55"] input[name=run_id]')["value"] == "55"
    assert any(
        a.get_text(strip=True) == "Все результаты задачи"
        for a in dom.select("[data-fresh-run] a[data-task-results-open]")
    )
    assert "Замер зала" not in (dom.select_one("[data-dock-context-data]") or {}).get("text", "")
    assert not BeautifulSoup(rendered(readonly=True), "html.parser").select(
        "[data-today-complete],[data-today-delegate]"
    )


@pytest.mark.parametrize("chat_available", [True, False])
def test_agenda_private_setup_uses_task_chat_not_results(chat_available):
    dom = BeautifulSoup(rendered(draft_flags={"setup_draft": True, "can_resume_setup": chat_available}), "html.parser")
    draft = dom.select_one('[data-today-item="plan:task:7:3"]')
    assert not draft.select('[data-task-results-open], [href$="/results"]')
    links = draft.select('a[href="/web/tasks/3?tab=agent"]')
    if chat_available:
        assert len(links) == 1 and links[0].get_text(strip=True) == "Завершить настройку с агентом"
    else:
        assert not links and "Не настроено" in draft.get_text()
    configured = dom.select_one('[data-today-item="plan:task:7:5"]')
    assert configured.select_one("a[data-task-results-open]")["href"] == "/web/tasks/5/results"


@pytest.mark.parametrize("width,theme", [(1440, "light"), (1440, "dark"), (390, "light"), (390, "dark")])
def test_chromium_confirm_cancel_result_modal_and_focus(width, theme):
    from playwright.sync_api import expect, sync_playwright

    from tests.unit_web.test_p22_t127_result_answers import content, payload

    # Real project templates and modal scripts; the network is isolated and responses are fixture-only.
    # Production PG+authenticated ASGI integration is separate rather than implied by this fixture.
    doc = rendered().replace(
        "<html>",
        f'<html lang="ru" data-theme="{theme}" class="{theme}"><head><meta name="viewport" content="width=device-width,initial-scale=1">'
        + "".join(
            f'<link rel="stylesheet" href="/static/css/{asset}.css">'
            for asset in ("shell", "today-agenda", "task-results")
        )
        + "".join(
            f'<script defer src="/static/js/{asset}.js"></script>' for asset in ("today-actions", "task-results-modal")
        )
        + "</head>",
    )
    posts = []
    gets = []

    def serve(route):
        req = route.request
        u = urlsplit(req.url)
        if u.netloc != "today.invalid":
            return route.abort()
        if u.path.startswith("/static/"):
            asset = ROOT / "app" / u.path.lstrip("/")
            return route.fulfill(path=asset) if asset.exists() else route.fulfill(status=404)
        if req.method == "POST":
            posts.append((u.path, req.post_data or ""))
            return route.fulfill(status=303, headers={"Location": "/web/"}, body="")
        if u.path.endswith("/results"):
            gets.append(req.url)
            return route.fulfill(content_type="text/html; charset=utf-8", body=content(payload()))
        return route.fulfill(content_type="text/html; charset=utf-8", body=doc)

    with sync_playwright() as pw:
        b = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        pg = b.new_page(viewport={"width": width, "height": 900}, color_scheme=theme, has_touch=width < 500)
        pg.route("**/*", serve)
        pg.goto("https://today.invalid/web/")
        trigger = pg.locator('[data-today-complete="3"]')
        trigger.click()
        dlg = pg.locator("#today-complete-dialog")
        expect(dlg).to_be_visible()
        expect(dlg).to_contain_text("Просроченный счёт")
        dlg.get_by_role("button", name="Отмена").click()
        expect(dlg).not_to_be_visible()
        expect(trigger).to_be_focused()
        trigger.click()
        pg.keyboard.press("Escape")
        expect(dlg).not_to_be_visible()
        assert not posts
        pg.locator('[data-agenda-group="today"] a[data-task-results-open]').click()
        expect(pg.locator("#task-results-modal")).to_be_visible()
        expect(pg.locator("#task-results-modal [data-task-results-view]")).to_be_visible()
        assert any("/web/tasks/5/results" in url and "partial=1" in url for url in gets)
        assert not posts
        pg.keyboard.press("Escape")
        expect(pg.locator("#task-results-modal")).not_to_be_visible()
        trigger.click()
        with pg.expect_request(lambda req: req.method == "POST" and req.url.endswith("/web/tasks/3/complete")):
            dlg.get_by_role("button", name="Закрыть задачу").click()
        expect(dlg).not_to_be_visible()
        assert [path for path, _ in posts] == ["/web/tasks/3/complete"] and "expected_version" in posts[0][1]
        b.close()
