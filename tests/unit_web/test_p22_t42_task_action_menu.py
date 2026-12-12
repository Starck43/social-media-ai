from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, FileSystemLoader

__source_only__ = True

ROOT = Path(__file__).resolve().parents[2]


def _render_task_card(item: dict) -> str:
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    return env.get_template("web/_task_item_card.html").render(
        item=item,
        csrf="csrf-token",
        can_assist=True,
        run_key="test-run",
    )


def _task(*, has_scenario: bool) -> dict:
    return {
        "id": 42 if has_scenario else 41,
        "title": "Собрать сводку",
        "description": "",
        "status": "todo",
        "status_label": "К выполнению",
        "priority": "medium",
        "priority_label": "Обычный",
        "visibility_label": "Личная",
        "href": f"/web/tasks/{42 if has_scenario else 41}",
        "delegable": has_scenario,
        "has_scenario": has_scenario,
        "scenario_name": "Сводка VK" if has_scenario else "",
        "run_revision": 7 if has_scenario else None,
        "due_at": None,
        "due_date": None,
        "next_run_at": None,
        "latest_run": None,
        "version": 3,
    }


def test_task_action_menu_uses_scenario_run_or_agent_delegation():
    manual_html = _render_task_card(_task(has_scenario=False))

    # No scenario: the dialog is offered, the run is not.
    assert "Чат с агентом" in manual_html
    assert "Поручить агенту" not in manual_html
    assert 'href="/web/chat?conversation=task:41"' in manual_html
    assert "data-task-chat-open" in manual_html
    assert "Выполнить сейчас" not in manual_html
    assert "Приступить к выполнению" not in manual_html

    unavailable_html = _render_task_card({**_task(has_scenario=False), "delegable": False})
    assert "Поручить агенту" not in unavailable_html

    scenario_html = _render_task_card(_task(has_scenario=True))

    # A scenario is exactly what may be executed and delegated.
    assert "Выполнить сейчас" in scenario_html
    assert "Поручить агенту" in scenario_html
    assert "Чат с агентом" in scenario_html
    assert 'action="/web/tasks/42/run"' in scenario_html
    assert 'class="task-hub-inline-form" data-task-run-form' in scenario_html
    assert 'name="expected_revision" value="7"' in scenario_html
    assert 'name="request_key" value="test-run-42"' in scenario_html
    assert 'data-task-quick-cmd="run"' in scenario_html
    assert 'data-task-quick-cmd="start"' not in scenario_html


def test_an_active_run_replaces_the_second_launch_control():
    item = {
        **_task(has_scenario=True),
        "active_run": {"id": 9, "status": "running", "status_label": "выполняется"},
    }

    html = _render_task_card(item)

    assert "data-task-run-open" in html
    assert 'data-task-run-status-url="/web/tasks/42/runs/9/status"' in html
    assert "data-task-run-form" not in html
    assert "Выполняется" in html


def test_available_delegation_without_scenario_opens_task_chat():
    html = _render_task_card({**_task(has_scenario=False), "delegable": True})
    assert "Поручить агенту" in html
    assert 'data-task-menu-command="delegate"' in html
    assert 'href="/web/chat?conversation=task:41"' in html
    assert "data-task-chat-open" in html
    assert "data-task-run-form" not in html


def test_paused_task_after_scenario_deletion_does_not_offer_run():
    html = _render_task_card(
        {
            **_task(has_scenario=False),
            "status": "paused",
            "scenario_id": None,
            "delegable": False,
            "run_revision": 7,
        }
    )
    assert "Выполнить сейчас" not in html
    assert "data-task-run-form" not in html
    assert "data-task-run-editor" not in html
    assert "Поручить агенту" not in html
    assert 'data-task-quick-cmd="edit"' in html


def test_action_menu_is_a_command_menu_and_uses_soft_repeated_cta():
    html = _render_task_card(_task(has_scenario=True))
    assert 'role="menu"' in html
    assert 'role="menuitem"' in html
    assert 'aria-haspopup="menu"' in html
    assert "data-popover-select" not in html
    assert "data-popover-option" not in html
    assert "aria-selected" not in html
    assert "ui-button-soft task-hub-run-btn" in html
    for command in ("close", "postpone", "edit", "cancel"):
        assert f'data-task-quick-cmd="{command}"' in html
