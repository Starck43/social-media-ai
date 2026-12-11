"""Rendered destructive controls for both task result modes."""

from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

__source_only__ = True


@pytest.mark.parametrize(
    "mode,kind,label",
    [
        ("analysis", "all", "Удалить сценарий и связанные данные"),
        ("collection", "collected", "Удалить собранные данные"),
    ],
)
def test_result_delete_link_is_confirmed_and_permission_gated(mode, kind, label):
    root = Path(__file__).resolve().parents[2]
    env = Environment(loader=FileSystemLoader(root / "app/web/templates"), autoescape=True)
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    env.filters["ui_label"] = str
    context = {
        "task": {"id": 12, "title": "Synthetic task", "status": "done", "source_names": [], "can_edit": True},
        "csrf": "signed-csrf-token",
        "mode": mode,
        "mode_label": "Results",
        "conclusions": (
            [
                {
                    "id": 1,
                    "content_statistics": {},
                    "raw_posts": [],
                    "raw_posts_count": 0,
                    "sentiment": {"score": None},
                    "coverage": {"incomplete": False},
                }
            ]
            if mode == "analysis"
            else []
        ),
        "digests": [],
        "collected_items": [{"id": 1, "text": "Stored publication", "metrics": {}}] if mode == "collection" else [],
        "unanalyzed_items": [],
        "run_count": 1,
        "has_denied_artifacts": False,
        "can_delete_results": True,
    }
    template = env.get_template("web/_task_results_content.html")
    html = template.render(**context)
    assert label in html
    assert 'action="/web/tasks/12/results/delete"' in html
    assert 'name="_csrf" value="signed-csrf-token"' in html
    assert f'name="kind" value="{kind}"' in html
    assert 'name="confirm" value="yes"' in html
    assert "data-confirm=" in html and "Восстановить удалённые данные нельзя" in html
    assert "data-task-results-delete" not in template.render(**{**context, "can_delete_results": False})
    # Analysis mode with only raw publications still offers the purge.
    analysis_raw_only = {**context, "mode": "analysis", "conclusions": [], "collected_items": [{"id": 2}]}
    assert 'name="kind" value="all"' in template.render(**analysis_raw_only)
    # Collection mode without collected items offers nothing.
    empty_collection = {**context, "mode": "collection", "collected_items": [], "conclusions": []}
    assert "data-task-results-delete" not in template.render(**empty_collection)
