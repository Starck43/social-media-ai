"""P22-T80 follow-up: source-only card results and measured run-phase progress."""

import importlib.util
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "task_card_progress", ROOT / "app/services/workspace/task_card_progress.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
counted_phase_progress = MODULE.counted_phase_progress


def phase(**changes):
    return {
        "label": "Анализ данных",
        "state": "running",
        "processed": 3,
        "total": 8,
        "percent": 37,
        **changes,
    }


def test_only_measured_current_running_phase_gets_percentage():
    receipt = {"status": "running", "phases": [phase()]}
    assert counted_phase_progress(receipt) == {
        "label": "Ход запуска · Анализ данных",
        "state": "running",
        "processed": 3,
        "total": 8,
        "percent": 37,
    }


@pytest.mark.parametrize(
    ("processed", "total", "reported", "expected"),
    [(3, 8, 38, 37), (2, 3, 67, 66), (3, 8, 50, 37), (0, 7, 0, 0), (7, 7, 100, 100)],
)
def test_measured_percentage_uses_integer_counts_not_producer_rounding(processed, total, reported, expected):
    measured = phase(processed=processed, total=total, percent=reported)
    result = counted_phase_progress({"status": "running", "phases": [measured]})
    assert result["percent"] == expected
    assert (result["processed"], result["total"]) == (processed, total)


@pytest.mark.parametrize(
    "changes",
    [
        {"total": None, "percent": None},
        {"processed": None},
        {"processed": True},
        {"total": True},
        {"total": 0},
        {"processed": 9},
        {"processed": -1},
        {"total": 1_000_000_001},
        {"percent": -1},
        {"percent": 101},
        {"percent": None},  # Canonical dry-run phases never have a measured percent.
        {"percent": True},
        {"state": "unknown"},  # Missing/stale worker heartbeat.
        {"state": "done"},
        {"state": "partial"},
        {"label": ""},
    ],
)
def test_unknown_stale_dry_run_and_invalid_counts_never_get_a_percent(changes):
    assert counted_phase_progress({"status": "running", "phases": [phase(**changes)]}) is None


@pytest.mark.parametrize("status", ["pending", "done", "cancelled", "failed", "unknown", "skipped"])
def test_terminal_or_queued_task_state_cannot_invent_run_percentage(status):
    assert counted_phase_progress({"status": status, "phases": [phase()]}) is None


def render_card(progress=None):
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    item = {
        "id": 2,
        "href": "/web/tasks/2",
        "title": "Task <private>",
        "status": "in_progress",
        "status_label": "В работе",
        "priority": "medium",
        "priority_label": "Обычный",
        "visibility_label": "Личная",
        "delegable": False,
        "latest_run": None,
        "active_run": {"id": 7, "status": "running", "progress": progress},
    }
    return env.get_template("web/_task_item_card.html").render(item=item, card_expanded=True)


def test_card_has_adjacent_results_route_and_existing_authorized_modal_hooks():
    html = render_card()
    links = html.split('<div class="task-hub-detail-links">', 1)[1]
    assert links.index("Открыть карточку задачи") < links.index("Посмотреть результат работы")
    assert 'href="/web/tasks/2/results"' in links
    assert 'data-task-results-open="/web/tasks/2/results"' in links
    assert 'data-task-results-card-href="/web/tasks/2"' in links
    assert 'data-task-results-title="#2: Task &lt;private&gt;"' in links
    assert "data-task-card-progress" not in html


def test_card_labels_measured_percentage_as_run_phase_not_task_completion():
    progress = counted_phase_progress({"status": "running", "phases": [phase()]})
    html = render_card(progress)
    assert "data-task-card-progress" in html
    assert "Ход запуска · Анализ данных" in html
    assert 'aria-valuenow="37"' in html
    assert "Обработано 3 из 8" in html
    assert "Процент выполнения задачи" not in html
