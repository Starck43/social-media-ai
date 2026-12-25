"""Bounded no-live-DB contracts for source/scenario operator navigation."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment

ROOT = Path(__file__).resolve().parents[2]


def test_source_and_scenario_pages_point_to_their_next_setup_step():
    source = (ROOT / "app/web/templates/web/source_detail.html").read_text()
    scenario = (ROOT / "app/web/templates/web/scenario_wizard.html").read_text()

    assert "/tasks?create=1&amp;source_id={{ source.id }}" not in source
    assert "Создать задачу для источника" not in source
    assert "Добавить задачу" not in source  # no duplicate collect/analyze buttons
    assert "{% if usage is not none or (canonical_create and not create and scenario_id) %}" in scenario
    assert "{% if canonical_create and draft.is_active %}" in scenario
    assert "/web/tasks/new?scenario_id=" in scenario
    assert "{% elif canonical_create %}" in scenario
    assert "can_create_tasks" not in scenario
    assert "Активируйте сценарий, чтобы создать задачу по нему." in scenario


def test_inactive_scenario_does_not_offer_prefill_that_the_task_form_would_drop():
    source = (ROOT / "app/web/templates/web/scenario_wizard.html").read_text()
    start = source.index("    {% if usage is not none or (canonical_create and not create and scenario_id) %}")
    end = source.index("    {% set ro =", start)
    usage_block = Environment().from_string(source[start:end])
    context = {
        "usage": {
            "total": 0,
            "active": 0,
            "paused": 0,
            "last_status": None,
            "next_run": "не запланирован",
            "tasks": [],
        },
        "scenario_id": 5,
        "canonical_create": True,
        "draft": SimpleNamespace(is_active=True),
    }

    active = usage_block.render(**context)
    context["draft"] = SimpleNamespace(is_active=False)
    inactive = usage_block.render(**context)

    assert "/web/tasks/new?scenario_id=5" in active
    assert "/web/tasks/new?scenario_id=" not in inactive
    assert "Активируйте сценарий, чтобы создать задачу по нему." in inactive
