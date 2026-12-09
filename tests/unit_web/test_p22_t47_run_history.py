"""Observable management UI and pinned-run progress regressions."""

import json
from datetime import date, datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from bs4 import BeautifulSoup

from tests.unit_web.test_p22_t40_task_ux_and_today_connections import _templates
from tests.unit_web.test_p22_t41_task_edit_ux import _detail_ctx

__source_only__ = True


def _run(status="running", steps=None, *, run_id=1):
    from app.core.pii import encrypt_pii

    return SimpleNamespace(
        id=run_id,
        status=status,
        effective_at=datetime(2026, 12, 6, 9, tzinfo=timezone.utc),
        trigger_id=4,
        admitted_inputs_encrypted=encrypt_pii(
            json.dumps(
                {
                    "plan": {
                        "steps": [
                            {"name": "collect", "operation": "social.collect"},
                            {"name": "analyze", "operation": "social.analyze", "scenario_id": 1},
                        ]
                    }
                }
            )
        ),
        result={"steps": steps or {}},
    )


def test_social_run_uses_two_stages_and_never_invents_running_percentage():
    from app.web.task_progress import canonical_run_progress

    job = SimpleNamespace(status="running", locked_at=datetime.now(timezone.utc), result={}, attempts=1)
    view = canonical_run_progress(_run(steps={"collect": {"status": "done", "count": 6}}), job)
    assert [phase["label"] for phase in view["phases"]] == ["Сбор данных", "Анализ полученных данных"]
    assert [phase["percent"] for phase in view["phases"]] == [100, None]
    assert [phase["state"] for phase in view["phases"]] == ["done", "running"]
    assert view["phases"][0]["processed"] == 6
    assert view["scheduled"] is True


@pytest.mark.parametrize("status", ["pending", "running", "failed", "unknown", "cancelled", "skipped", "done"])
def test_history_renders_russian_states_timestamp_and_shared_progress_component(status):
    from app.web.task_progress import canonical_run_progress

    view = canonical_run_progress(_run(status))
    ctx = _detail_ctx()
    ctx["receipts"] = [view]
    html = _templates().get_template("web/task_hub_detail.html").render(**ctx)
    soup = BeautifulSoup(html, "html.parser")
    history = soup.select_one("[data-task-run-history]")
    assert "задание №" not in history.get_text()
    assert status not in history.get_text()
    assert "По расписанию" in history.get_text()
    assert history.select_one("time").get_text().strip() != "—"
    assert len(history.select('[role="progressbar"]')) == 2


def test_stale_worker_is_unconfirmed_and_completed_steps_remain_visible():
    from app.web.task_progress import canonical_run_progress

    job = SimpleNamespace(status="running", locked_at=None, result={}, attempts=1)
    view = canonical_run_progress(_run(steps={"collect": {"status": "done", "count": 3}}), job)
    assert view["phases"][0]["percent"] == 100
    assert view["phases"][1]["state"] == "unknown"
    assert "обновления" in view["phases"][1]["note"]


def test_manage_status_is_read_only_and_completion_shares_action_group():
    ctx = _detail_ctx()
    html = _templates().get_template("web/task_hub_detail.html").render(**ctx)
    soup = BeautifulSoup(html, "html.parser")
    assert soup.select_one('[data-pill-field="status"]') is None
    action_group = soup.select_one('[aria-labelledby="task-actions-heading"]')
    assert action_group.select_one('form[action*="/close/preview"]') is not None
    assert "Вернуть в «Ожидает»" not in action_group.get_text()
    assert "Взять в работу" not in action_group.get_text()
    pause = soup.select_one("[data-pause-card]")
    assert pause.select_one('input[name="pause_schedule"]')["value"] == "yes"
    assert pause.select_one('input[type="checkbox"][name="pause_schedule"]') is None


def test_paused_management_shows_resume_without_independent_status_toggle():
    ctx = _detail_ctx(paused=True)
    soup = BeautifulSoup(_templates().get_template("web/task_hub_detail.html").render(**ctx), "html.parser")
    assert "Возобновить задачу" in soup.get_text()
    assert soup.select_one("[data-pause-toggle]") is None


def test_all_day_schedule_cutoff_is_inclusive_in_task_timezone():
    from app.services.task_run_triggers import schedule_cutoff

    task = SimpleNamespace(due_at=None, due_date=date(2026, 12, 6), timezone="Europe/Kirov")
    cutoff = schedule_cutoff(task)
    assert cutoff == datetime(2026, 12, 6, 23, 59, 59, 999999, tzinfo=ZoneInfo("Europe/Kirov"))
    task.due_at = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)
    assert schedule_cutoff(task) == task.due_at
    task.due_at = task.due_date = None
    assert schedule_cutoff(task) is None


def test_browser_progress_polling_updates_without_reloading_editor():
    """Real templates/assets in Chromium, simulated HTTP run projection only."""
    from pathlib import Path

    from playwright.sync_api import sync_playwright

    from app.web.task_progress import canonical_run_progress

    ctx = _detail_ctx()
    ctx["receipts"] = [canonical_run_progress(_run("pending"))]
    template = _templates()
    html = template.get_template("web/task_hub_detail.html").render(**ctx)
    done = canonical_run_progress(
        _run("done", {"collect": {"status": "done", "count": 6}, "analyze": {"status": "done", "count": 6}})
    )
    final_html = template.get_template("web/_task_run_history.html").render(receipts=[done])
    static = Path(__file__).resolve().parents[2] / "app" / "static"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium")
        for width, theme in ((1280, "dark"), (390, "light")):
            page = browser.new_page(viewport={"width": width, "height": 1000})

            def route(request):
                path = request.request.url.split("http://task.test", 1)[-1].split("?", 1)[0]
                if path.endswith("/run-history"):
                    request.fulfill(status=200, content_type="text/html", body=final_html)
                elif path.startswith("/static/"):
                    asset = static / path[len("/static/") :]
                    request.fulfill(status=200, path=str(asset)) if asset.is_file() else request.fulfill(status=404)
                elif path == "/web/tasks/9":
                    request.fulfill(status=200, content_type="text/html", body=html)
                else:
                    request.fulfill(status=200, body="")

            page.route("http://task.test/**", route)
            page.goto("http://task.test/web/tasks/9")
            page.evaluate("document.documentElement.dataset.theme = '" + theme + "'")
            history = page.locator("[data-task-run-history]")
            assert history.locator('[role="progressbar"]').count() == 2
            page.wait_for_function(
                "document.querySelector('[data-task-run-history] [data-live=\"false\"]')", timeout=12000
            )
            assert "Выполнено" in history.inner_text()
            assert history.locator('[aria-valuenow="100"]').count() == 2
            assert history.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            page.close()
        browser.close()


def test_latest_run_summary_and_dock_context_use_russian_status():
    ctx = _detail_ctx()
    ctx["actions"]["latest_run"] = {"run_id": 1, "status": "pending"}
    soup = BeautifulSoup(_templates().get_template("web/task_hub_detail.html").render(**ctx), "html.parser")
    context = json.loads(soup.select_one("[data-dock-context-data]").string)
    assert context["summary"].endswith("последний запуск: В очереди")
    assert "pending" not in soup.get_text()


def test_run_history_shows_latest_three_and_toggles_remaining():
    from app.web.task_progress import canonical_run_progress

    tpl = _templates().get_template("web/_task_run_history.html")
    three = [canonical_run_progress(_run("done", run_id=idx)) for idx in range(3, 0, -1)]
    soup_three = BeautifulSoup(tpl.render(receipts=three), "html.parser")
    assert len(soup_three.select(".task-run-card")) == 3
    assert soup_three.select_one("[data-run-history-toggle]") is None
    assert soup_three.select("[data-run-history-extra]") == []

    five = [canonical_run_progress(_run("done", run_id=idx)) for idx in range(5, 0, -1)]
    soup_five = BeautifulSoup(tpl.render(receipts=five), "html.parser")
    cards = soup_five.select(".task-run-card")
    assert len(cards) == 5
    assert [c.has_attr("hidden") for c in cards] == [False, False, False, True, True]
    assert len(soup_five.select("[data-run-history-extra]")) == 2
    toggle = soup_five.select_one("[data-run-history-toggle]")
    assert toggle is not None
    assert toggle["aria-expanded"] == "false"
    assert "Показать остальные запуски (2)" in toggle.get_text()


def test_browser_run_history_toggle_preserves_state_across_live_poll():
    from pathlib import Path

    from playwright.sync_api import sync_playwright

    from app.web.task_progress import canonical_run_progress

    ctx = _detail_ctx()
    ctx["receipts"] = [canonical_run_progress(_run("pending", run_id=5))] + [
        canonical_run_progress(_run("done", run_id=idx)) for idx in range(4, 0, -1)
    ]
    template = _templates()
    html = template.get_template("web/task_hub_detail.html").render(**ctx)
    done_receipts = [canonical_run_progress(_run("done", run_id=idx)) for idx in range(5, 0, -1)]
    final_html = template.get_template("web/_task_run_history.html").render(receipts=done_receipts)
    static = Path(__file__).resolve().parents[2] / "app" / "static"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium")
        page = browser.new_page(viewport={"width": 1280, "height": 1000})

        def route(request):
            path = request.request.url.split("http://task.test", 1)[-1].split("?", 1)[0]
            if path.endswith("/run-history"):
                request.fulfill(status=200, content_type="text/html", body=final_html)
            elif path.startswith("/static/"):
                asset = static / path[len("/static/") :]
                request.fulfill(status=200, path=str(asset)) if asset.is_file() else request.fulfill(status=404)
            elif path == "/web/tasks/9":
                request.fulfill(status=200, content_type="text/html", body=html)
            else:
                request.fulfill(status=200, body="")

        page.route("http://task.test/**", route)
        page.goto("http://task.test/web/tasks/9")

        history = page.locator("[data-task-run-history]")
        toggle = history.locator("[data-run-history-toggle]")
        assert history.locator(".task-run-card:visible").count() == 3
        assert toggle.get_attribute("aria-expanded") == "false"
        assert "Показать остальные запуски (2)" in toggle.inner_text()

        toggle.click()
        assert history.locator(".task-run-card:visible").count() == 5
        assert toggle.get_attribute("aria-expanded") == "true"
        assert "Скрыть остальные запуски" in toggle.inner_text()

        page.wait_for_function("document.querySelector('[data-task-run-history] [data-live=\"false\"]')", timeout=12000)
        assert history.locator(".task-run-card:visible").count() == 5
        assert toggle.get_attribute("aria-expanded") == "true"
        assert "Скрыть остальные запуски" in toggle.inner_text()

        toggle.click()
        assert history.locator(".task-run-card:visible").count() == 3
        assert toggle.get_attribute("aria-expanded") == "false"
        assert "Показать остальные запуски (2)" in toggle.inner_text()
        page.close()
        browser.close()
