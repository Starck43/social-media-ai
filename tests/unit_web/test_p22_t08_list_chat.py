"""Source-level regression for the shared task chat drawer on the hub list."""

from pathlib import Path
from types import SimpleNamespace

from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, StrictUndefined

__source_only__ = True


def test_hub_list_renders_one_unloaded_drawer_for_eligible_card_links():
    templates = Path(__file__).resolve().parents[2] / "app" / "web" / "templates"
    env = Environment(
        loader=ChoiceLoader(
            [DictLoader({"web/base.html": "{% block content %}{% endblock %}"}), FileSystemLoader(templates)]
        ),
        undefined=StrictUndefined,
        autoescape=True,
    )
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    items = [
        {
            "id": task_id,
            "title": title,
            "href": f"/web/tasks/{task_id}",
            "status": "todo",
            "priority": "medium",
            "priority_label": "Обычный",
            "status_label": "К выполнению",
            "visibility_label": "Личная",
            "due_at": None,
            "due_date": None,
            "next_run_at": None,
            "latest_run": None,
            "editable": False,
            "delegable": eligible,
        }
        for task_id, title, eligible in (
            (23, 'Проверить "сводку"', True),
            (24, "Уточнить сроки", True),
            (25, "Работа по сценарию", False),
        )
    ]

    html = env.get_template("web/task_hub.html").render(
        page={
            "scope": "mine",
            "source": "local",
            "show_local": True,
            "show_services": False,
            "can_team": False,
            "next_before_id": None,
            "items": items,
        },
        perms=SimpleNamespace(can=lambda *_: False),
        decisions={"items": [], "total": 0},
    )

    assert 'href="/web/chat?conversation=task:23"' in html
    assert 'href="/web/chat?conversation=task:24"' in html
    assert 'href="/chat?conversation=task:25"' not in html
    assert 'data-task-chat-title="Проверить &#34;сводку&#34;"' in html
    assert html.count('id="task-chat-drawer"') == 1
    iframe = html.split("<iframe", 1)[1].split(">", 1)[0]
    assert "src=" not in iframe
