"""Rendered task header and truthful waiting presentation."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from bs4 import BeautifulSoup

from app.web.deps import human_datetime
from app.web.task_progress import run_waiting_reason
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
