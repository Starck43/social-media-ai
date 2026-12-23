"""P22-T142: task list run state — upward menu, failure reason, restart, borders."""

from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

__source_only__ = True

ROOT = Path(__file__).resolve().parents[2]


def _env() -> Environment:
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=select_autoescape(("html",)))
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    return env


def _item(**changes) -> dict:
    base = {
        "id": 1,
        "title": "Собрать сводку",
        "description": "",
        "status": "in_progress",
        "status_label": "В работе",
        "priority": "high",
        "priority_label": "Высокий",
        "visibility_label": "Личная",
        "href": "/web/tasks/1",
        "delegable": True,
        "has_scenario": True,
        "scenario_name": "Сводка VK",
        "run_revision": 9,
        "due_at": None,
        "due_date": None,
        "next_run_at": None,
        "latest_run": None,
        "version": 3,
        "overdue": False,
    }
    base.update(changes)
    return base


def _render(item: dict) -> str:
    return _env().get_template("web/_task_item_card.html").render(
        item=item, csrf="csrf-token", can_assist=True, run_key="test-run"
    )


def test_action_menu_uses_the_upward_placement_branch():
    html = _render(_item())
    assert "data-shell-popover data-popover-commands" in html


def test_failed_last_run_marks_the_row_with_a_hover_hint():
    item = _item(
        latest_run={
            "run_id": 38,
            "status": "unknown",
            "status_label": "Результат требует проверки",
            "outcome_title": "Результат запуска не подтверждён",
            "outcome_hint": "Проверьте историю запуска перед повтором.",
        }
    )
    html = _render(item)
    assert 'data-run-failed="true"' in html
    assert 'data-run-state="unknown"' in html
    assert "task-hub-pill--run-failed" in html
    assert 'title="Проверьте историю запуска перед повтором."' in html


def test_failed_last_run_offers_a_restart_button_with_a_distinct_request_key():
    item = _item(
        latest_run={"run_id": 38, "status": "failed", "status_label": "Ошибка", "outcome_hint": "Причина"}
    )
    html = _render(item)
    assert "data-task-restart" in html
    assert 'value="test-run-retry-1"' in html
    # The ordinary launch control stays available alongside it.
    assert 'value="test-run-1"' in html


def test_done_row_does_not_offer_restart_or_failure_marker():
    item = _item(status="done", status_label="Завершено", latest_run={"run_id": 1, "status": "done"})
    html = _render(item)
    assert "data-task-restart" not in html
    assert "task-hub-pill--run-failed" not in html
    assert 'data-run-failed="false"' in html


def test_overdue_flag_reaches_the_row_markup():
    html = _render(_item(overdue=True))
    assert 'data-overdue="true"' in html
    assert 'data-overdue="false"' not in html


def test_status_borders_use_theme_tokens():
    css = (ROOT / "app/static/css/task-list.css").read_text()
    assert '.task-hub-row[data-work-status="done"]' in css
    assert '.task-hub-row[data-run-failed="true"]' in css
    assert '.task-hub-row[data-overdue="true"]' in css
    assert "var(--color-success)" in css
    assert "var(--color-danger)" in css
    assert "var(--color-warning)" in css


def test_run_history_renders_the_failure_reason():
    view = {
        "run_id": 38,
        "status": "unknown",
        "status_label": "Результат требует проверки",
        "effective_at": "2026-12-23T20:20:35+00:00",
        "scheduled": False,
        "waiting_reason": "Результат предыдущей попытки не подтверждён.",
        "phases": [],
        "live": False,
        "task_id": 1,
        "can_cancel": False,
        "outcome": {
            "tone": "warning",
            "title": "Результат запуска не подтверждён",
            "message": "Запуск завершился без подтверждённого результата.",
            "hint": "Проверьте историю запуска перед повтором.",
        },
    }
    html = _env().get_template("web/_task_run_history.html").render(receipts=[view], task_id=1, csrf="c")
    assert "task-run-outcome" in html
    assert "Результат запуска не подтверждён" in html
    assert "Проверьте историю запуска перед повтором." in html
