"""Rendered destructive controls for both task result modes."""

from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

__source_only__ = True


@pytest.mark.parametrize("mode,kind", [("analysis", "analysis"), ("collection", "collected")])
def test_result_delete_form_is_confirmed_and_permission_gated(mode, kind):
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
        "run_count": 1,
        "has_denied_artifacts": False,
        "can_delete_results": True,
    }
    template = env.get_template("web/_task_results_content.html")
    html = template.render(**context)
    assert 'action="/web/tasks/12/results/delete"' in html
    assert 'name="_csrf" value="signed-csrf-token"' in html
    assert f'name="kind" value="{kind}"' in html
    assert 'name="confirm" value="yes" required' in html
    assert "Восстановить удалённые данные нельзя" in html
    assert "data-task-results-delete" not in template.render(**{**context, "can_delete_results": False})
    mismatched_items = (
        {"conclusions": [], "collected_items": [{"id": 1, "text": "Stored publication", "metrics": {}}]}
        if mode == "analysis"
        else {
            "conclusions": [
                {
                    "id": 1,
                    "content_statistics": {},
                    "raw_posts": [],
                    "raw_posts_count": 0,
                    "sentiment": {"score": None},
                    "coverage": {"incomplete": False},
                }
            ],
            "collected_items": [],
        }
    )
    assert "data-task-results-delete" not in template.render(**{**context, **mismatched_items})
