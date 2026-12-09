"""Rendered task header and truthful waiting presentation."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from bs4 import BeautifulSoup

from app.web.deps import human_datetime
from tests.unit_web.test_p22_t41_task_edit_ux import _detail_ctx, _templates

__source_only__ = True


def test_pills_are_inside_heading_with_retry_form_and_target_binding():
    context = _detail_ctx(has_scenario=True)
    context["actions"]["actions"].append({"reference": "retry_run", "revision": 2, "replace_run_id": 55})
    soup = BeautifulSoup(_templates().get_template("web/task_hub_detail.html").render(**context), "html.parser")
    heading = soup.select_one("header.shell-page-heading")
    assert heading.select_one("h1") and heading.select_one(".task-hub-pills.task-editor-tags")
    assert soup.select_one("[data-task-drawer-root] .task-hub-pills") is None
    retry = soup.select_one('input[name="replace_run_id"]')
    assert retry["value"] == "55"
    assert "Повторить запуск сценария" in retry.find_parent("form").get_text()


def test_waiting_reason_distinguishes_queue_from_started_retry_and_localizes_time():
    from app.web.task_progress import run_waiting_reason

    now = datetime.now(timezone.utc)
    run = SimpleNamespace(status="pending", result=None)
    job = SimpleNamespace(attempts=0, started_at=None, run_at=now - timedelta(minutes=5))
    reason = run_waiting_reason(run, job, now=now)
    assert "ещё не принял" in reason and "повторить" in reason
    assert "не работает" not in reason
    job.attempts = 1
    assert "уже начинал" in run_waiting_reason(run, job, now=now)
    assert "T" not in human_datetime(now, tz="Europe/Kirov")
    run.status = "skipped"
    assert "предыдущий запуск" in run_waiting_reason(run, job, now=now)


def test_browser_header_pill_heights_and_placement():
    from pathlib import Path

    from playwright.sync_api import sync_playwright

    static = Path(__file__).resolve().parents[2] / "app/static"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium")
        for embedded in (False, True):
            ctx = _detail_ctx(has_scenario=True)
            ctx["embedded_editor"] = embedded
            html = _templates().get_template("web/task_hub_detail.html").render(**ctx)
            page = browser.new_page(viewport={"width": 1100, "height": 900})

            def handle(route):
                path = route.request.url.split("http://task.test", 1)[-1].split("?", 1)[0]
                asset = static / path.removeprefix("/static/")
                if path.startswith("/static/") and asset.is_file():
                    route.fulfill(status=200, path=str(asset))
                elif path == "/web/tasks/9":
                    route.fulfill(status=200, content_type="text/html", body=html)
                else:
                    route.fulfill(status=200, body="")

            page.route("http://task.test/**", handle)
            page.goto("http://task.test/web/tasks/9")
            page.wait_for_load_state("networkidle")
            boxes = page.locator("header .task-hub-pills .task-hub-pill").evaluate_all(
                "els => els.map(el => ({height:el.getBoundingClientRect().height, top:el.getBoundingClientRect().top}))"
            )
            assert len(boxes) >= 3
            assert all(box["height"] == 32 for box in boxes)
            if not embedded:
                title = page.locator("header h1").bounding_box()
                assert min(box["top"] for box in boxes) >= title["y"] + title["height"]
            page.close()
        browser.close()


def test_cancelled_run_has_no_waiting_phases_and_analysis_explains_dependency():
    from app.web.task_progress import canonical_run_progress
    from tests.unit_web.test_p22_t47_run_history import _run

    cancelled = canonical_run_progress(_run("cancelled"))
    assert cancelled["status_label"] == "Отменён"
    assert all(phase["note"] != "Ожидает" for phase in cancelled["phases"])
    waiting = canonical_run_progress(_run("pending"))
    assert waiting["phases"][1]["note"] == "Начнётся после предыдущего этапа"
