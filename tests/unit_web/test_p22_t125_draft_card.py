"""Task number and draft-aware navigation: use only synthetic data."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader

__source_only__ = True

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("expanded", [False, True])
@pytest.mark.parametrize(
    "draft, chat, secondary",
    [
        (False, False, "Посмотреть результат работы"),
        (True, False, None),
        (True, True, "Завершить настройку с агентом"),
    ],
)
def test_task_heading_and_secondary_link(expanded, draft, chat, secondary):
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    item = dict(
        id=217, title="Тест <А>", href="/web/tasks/217", status="todo", setup_draft=draft, can_resume_setup=chat
    )
    soup = BeautifulSoup(
        env.get_template("web/_task_item_card.html").render(item=item, card_expanded=expanded), "html.parser"
    )
    title = soup.select_one(".task-hub-title")
    links = soup.select(".task-hub-detail-links a")
    assert title.get_text(strip=True) == "#217: Тест <А>"
    assert links[0]["href"] == item["href"]
    assert [link.get_text(strip=True) for link in links[1:]] == ([secondary] if secondary else [])
    if draft:
        assert title["href"] == item["href"] and not title.has_attr("data-task-results-open")
        assert not soup.select_one(".task-hub-detail-links [data-task-results-open]")
        if chat:
            assert links[1]["href"] == "/web/tasks/217?tab=agent"
    else:
        assert title["href"] == links[1]["href"] == "/web/tasks/217/results"


@pytest.mark.asyncio
async def test_latest_private_marker_controls_draft_presence():
    from sqlalchemy import create_engine

    from app.models import AgentMessage
    from app.services.task_editor_drafts import MARKER, unconfigured_draft_ids

    # A disposable in-memory DB exercises the actual SQL query, without a shared schema or credentials.
    with create_engine("sqlite://").connect() as db:
        db = db.execution_options(schema_translate_map={AgentMessage.__table__.schema: None})
        db.exec_driver_sql(
            "CREATE TABLE task_chat_bindings (tenant_id INTEGER, user_id INTEGER, task_id INTEGER, session_id INTEGER)"
        )
        db.exec_driver_sql(
            "CREATE TABLE agent_messages (id INTEGER PRIMARY KEY, tenant_id INTEGER, session_id INTEGER, role TEXT, content TEXT)"
        )

        async def execute(query):
            return db.execute(query)

        session = SimpleNamespace(execute=execute)
        for task, tenant, actor in [(1, 1, 2), (2, 1, 3), (3, 2, 2), (4, 1, 2), (5, 1, 2), (6, 1, 2)]:
            db.exec_driver_sql("INSERT INTO task_chat_bindings VALUES (?,?,?,?)", (tenant, actor, task, task))
            db.exec_driver_sql(
                "INSERT INTO agent_messages VALUES (NULL,?,?,?,?)",
                (tenant, task, "user", MARKER + json.dumps({"fields": {"task_type": "social"}})),
            )
        for task, payload in [
            (4, {"fields": {}}),
            (5, {"fields": {"task_type": "social"}, "plan_revision": 1}),
            (6, None),
        ]:
            db.exec_driver_sql(
                "INSERT INTO agent_messages VALUES (NULL,1,?,'user',?)", (task, MARKER + json.dumps(payload))
            )
        assert await unconfigured_draft_ids(session, (1, 2), [1, 2, 3, 4, 5, 6]) == {1}
        assert await unconfigured_draft_ids(session, (1, 2), []) == set()
