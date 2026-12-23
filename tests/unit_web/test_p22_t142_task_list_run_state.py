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
    assert 'title="Результат запуска не подтверждён Проверьте историю запуска перед повтором."' in html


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


def test_hint_carries_both_the_reason_and_the_advice():
    # task_checkpoint_limit has a title and a hint; the hover hint must name
    # the cause, not only the advice.
    item = _item(
        latest_run={
            "run_id": 40,
            "status": "failed",
            "status_label": "Ошибка",
            "outcome_title": "Слишком большой объём промежуточных данных",
            "outcome_hint": "Сократите окно сбора или число источников.",
        }
    )
    html = _render(item)
    assert 'title="Слишком большой объём промежуточных данных Сократите окно сбора или число источников."' in html


def test_done_border_wins_over_a_failed_last_run():
    # A closed task keeps its success border even when its last run failed:
    # the failure rule is scoped with :not([data-work-status="done"]).
    css = (ROOT / "app/static/css/task-list.css").read_text()
    assert '.task-hub-row[data-run-failed="true"]:not([data-work-status="done"])' in css


# --- service-path regressions (audit finding: criterion 6) -----------------


class _Rows(list):
    def all(self):
        return list(self)


class _Session:
    def __init__(self, rows):
        self.rows = rows

    async def scalars(self, _query):
        return _Rows(self.rows)


def _run(task_id, status, result):
    from types import SimpleNamespace

    return SimpleNamespace(id=1, task_id=task_id, status=status, result=result)


def test_latest_runs_carries_the_bounded_outcome_for_a_failed_run():
    import asyncio

    from app.services.workspace.task_hub import _latest_runs

    session = _Session([_run(1, "failed", {"code": "task_checkpoint_limit"})])
    latest = asyncio.run(_latest_runs(session, [1]))
    assert latest[1]["outcome_title"] == "Слишком большой объём промежуточных данных"
    assert latest[1]["outcome_hint"] == "Сократите окно сбора или число источников."


def test_latest_runs_has_no_failure_outcome_for_a_done_run():
    import asyncio

    from app.services.workspace.task_hub import _latest_runs

    session = _Session([_run(2, "done", {"coverage": "complete"})])
    latest = asyncio.run(_latest_runs(session, [2]))
    assert latest[2]["status"] == "done"
    assert latest[2]["outcome_title"] == "Выполнено"


def test_task_list_marks_overdue_open_task_and_skips_done(monkeypatch):
    import asyncio
    from datetime import date
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.planner.canonical_tasks import CanonicalTaskOut
    from app.services.workspace import task_hub as hub

    class _Session:
        def __init__(self, rows):
            self.queue = [rows]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        def begin(self):
            return self

        async def scalars(self, _q):
            return _Rows(self.queue.pop(0) if self.queue else [])

        async def scalar(self, _q):
            return None

        async def execute(self, _q):
            return _Rows([])

    def _task(task_id, **changes):
        values = {
            "id": task_id,
            "title": "T",
            "description": "",
            "assignee_id": None,
            "due_at": None,
            "due_date": None,
            "timezone": "UTC",
            "priority": "medium",
            "status": "todo",
            "version": 1,
            "visibility": "private",
            "owner_user_id": 8,
            "category": "",
            "tags": [],
            "contact_id": None,
            "parent_id": None,
            "recurrence": None,
            "series_id": task_id,
            "occurrence_key": "once",
            "recurrence_source": "planner",
            "completed_at": None,
        }
        values.update(changes)
        return CanonicalTaskOut(**values)

    row_overdue = SimpleNamespace(
        id=1, status="todo", due_date=date(2020, 1, 1), due_at=None, timezone="UTC"
    )
    row_done = SimpleNamespace(
        id=2, status="done", due_date=date(2020, 1, 1), due_at=None, timezone="UTC"
    )
    session = _Session([row_overdue, row_done])
    monkeypatch.setattr(hub, "async_session_maker", lambda: session)
    monkeypatch.setattr(hub.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr(hub.task_service, "visibility", staticmethod(lambda *_a: True))
    monkeypatch.setattr(hub.task_service, "filter_list", staticmethod(lambda q, _i, _v: q))
    monkeypatch.setattr(
        hub.task_service,
        "project_for_actor",
        AsyncMock(return_value=[_task(1), _task(2, status="done")]),
    )
    monkeypatch.setattr(hub, "_latest_runs", AsyncMock(return_value={}))
    monkeypatch.setattr(hub, "_active_runs", AsyncMock(return_value={}))
    monkeypatch.setattr(hub, "_task_triggers", AsyncMock(return_value={}))
    monkeypatch.setattr(hub, "_task_scenarios", AsyncMock(return_value={}))
    monkeypatch.setattr(hub, "_delegable", AsyncMock(return_value=set()))
    monkeypatch.setattr(hub.task_service, "_can_edit", AsyncMock(return_value=False))
    monkeypatch.setattr(hub, "has_permission", lambda *_a: True)

    page = asyncio.run(hub.task_list(scope="mine"))
    by_id = {item["id"]: item for item in page["items"]}
    assert by_id[1]["overdue"] is True
    assert by_id[2]["overdue"] is False
