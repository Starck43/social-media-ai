"""Rendered destructive controls for both task result modes."""

from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

__source_only__ = True


@pytest.mark.parametrize(
    "mode,kind,label,confirm_label",
    [
        ("analysis", "all", "Очистить результаты", "Очистить"),
        ("collection", "collected", "Удалить собранные данные", "Удалить"),
    ],
)
def test_result_delete_link_is_confirmed_and_permission_gated(mode, kind, label, confirm_label):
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
    assert "Удалить сценарий и связанные данные" not in html
    assert "data-results-quick-delete-hint" not in html
    assert "data-analysis-delete-hint" not in html
    assert "data-collected-delete-hint" not in html
    if mode == "analysis":
        assert "Результаты анализа" in html
        assert "Выводы агента" not in html
        assert "Смотреть собранный контент" in html
        assert "Публикации для ручного анализа" not in html
        assert "Сценарий и настройки задачи сохранятся" in html
    assert f'data-confirm-label="{confirm_label}"' in html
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


def test_conclusion_header_places_title_before_multi_source_details():
    root = Path(__file__).resolve().parents[2]
    env = Environment(loader=FileSystemLoader(root / "app/web/templates"), autoescape=True)
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    env.filters["ui_label"] = str
    html = env.get_template("web/_task_results_content.html").render(
        task={"id": 2, "title": "Анна Стрижова", "status": "in_progress", "source_names": [], "can_edit": True},
        csrf="tok",
        mode="analysis",
        mode_label="Анализ по сценарию",
        conclusions=[
            {
                "id": 10,
                "display_title": "Поздравление дочери",
                "analyzed_at": "2026-12-23 12:04",
                "window_start": "2026-11-22 14:11",
                "window_end": "2026-12-22 23:14",
                "sources": [
                    {"platform_label": "VK", "source_name": "Анна Стрижова"},
                    {"platform_label": "Telegram", "source_name": "Дизайн-канал"},
                ],
                "content_statistics": {},
                "raw_posts": [],
                "raw_posts_count": 0,
                "sentiment": {"score": 0.95},
                "coverage": {"incomplete": False},
            },
            {
                "id": 11,
                "display_title": "Предыдущий период",
                "analyzed_at": "2026-12-13 01:57",
                "platform_label": "VK",
                "source_name": "Анна Стрижова",
                "content_statistics": {},
                "raw_posts": [],
                "raw_posts_count": 0,
                "sentiment": {"score": None},
                "coverage": {"incomplete": False},
            },
        ],
        digests=[],
        collected_items=[],
        unanalyzed_items=[],
        run_count=2,
        has_denied_artifacts=False,
        can_delete_results=True,
    )
    title_pos = html.index("Поздравление дочери")
    actions_pos = html.index("task-result-conclusion-actions")
    details_pos = html.index("task-result-conclusion-details")
    assert title_pos < actions_pos < details_pos
    assert html.count("task-result-source-chip") == 3
    assert "Telegram" in html and "Дизайн-канал" in html
    assert "VK" in html and "Анна Стрижова" in html
