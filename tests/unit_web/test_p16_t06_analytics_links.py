"""P16-T06 analytics task links: `/tasks/{id}` is the canonical planner
surface. Visible native plans and explicitly linked, readable aliases
render as links with plannertask.view. Generated defaults and inaccessible or
unmapped tasks render as plain labels."""

from __future__ import annotations

import ast
import importlib.util
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).resolve().parents[2]


def _functions(*names):
    tree = ast.parse((ROOT / "app/web/analytics.py").read_text())

    class NoAppImports(ast.NodeTransformer):
        def visit_ImportFrom(self, node):
            return None if node.module and node.module.startswith("app.") else node

    nodes = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            node.decorator_list = []
            nodes.append(NoAppImports().visit(node))
    assert len(nodes) == len(names)
    module = ast.Module(
        body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *nodes],
        type_ignores=[],
    )
    scope = {"Form": lambda default=None, **_kwargs: default}
    exec(compile(ast.fix_missing_locations(module), "app/web/analytics.py", "exec"), scope)
    return scope


class _Query:
    def __init__(self, value=None):
        self.value = value

    def filter(self, **_kwargs):
        return self

    async def first(self):
        return self.value


def _retry_scope(tasks, *, perms):
    from app.services.ai.analysis_retry import parse_staged_window

    scope = _functions("_retry_job_state", "_analysis_retry_context")
    readers = AsyncMock(return_value=(list(tasks), {}, {}))
    scope.update(
        AIAnalytics=NS(objects=NS()),
        AgentScenario=NS(objects=NS(filter=lambda **_kwargs: _Query(None))),
        _analysis_readers=readers,
        CollectedItem=NS(objects=NS(count_for_source=AsyncMock(return_value=0))),
        Job=NS(objects=NS(filter=lambda **_kwargs: _Query(None))),
        JobManager=lambda: NS(
            source_progress_jobs=AsyncMock(return_value=[]),
            pending_analysis_retry_matches=Mock(return_value=False),
        ),
        tenant_scope=lambda _tenant_id: nullcontext(),
        parse_staged_window=parse_staged_window,
        project_job=lambda *_args: {"status": "pending", "label": "В очереди"},
        perms_can=lambda _request, model, action: (model, action) in perms,
        _safe_analytics_return=lambda value: value if isinstance(value, str) and value.startswith("/") else None,
        _analytics_url=lambda _request, path, **kwargs: path + "?return_to=" + kwargs.get("return_to", ""),
        render_analysis=lambda *_args, **_kwargs: {"display_title": "saved"},
    )
    display = {
        "coverage": {"incomplete": False},
        "analysis_summary": "complete summary",
        "content_window_start": "2026-09-10T12:30:00+00:00",
        "content_window_end": "2026-09-10T19:45:00+00:00",
        "scenario_metadata": {},
    }
    row = NS(id=1127, tenant_id=7, source_id=2939, source=NS(tenant_id=7, is_active=True, name="Source"))
    return scope, row, display, readers


def _task(task_id, name, *, linked):
    sources = [NS(id=2939)] if linked else []
    return NS(id=task_id, name=name, sources=sources)


@pytest.mark.asyncio
async def test_source_linked_mapped_task_renders_canonical_link():
    scope, row, display, readers = _retry_scope(
        [_task(51, "Daily analysis", linked=True)],
        perms={("agenttask", "view"), ("plannertask", "view")},
    )

    readers.return_value[1][51] = 77
    context = await scope["_analysis_retry_context"](NS(), row, display, origin_url="/analytics/1127")

    assert context["task_labels"] == []
    assert context["task_links"] == [
        {"id": 51, "name": "Daily analysis", "linked": True, "url": "/tasks/77?return_to=/analytics/1127"}
    ]
    readers.assert_awaited_once_with(7, 2939, source_is_active=True, can_open=True)


@pytest.mark.asyncio
async def test_native_readers_deduplicate_visible_aliases_and_keep_return_path():
    scope, row, display, readers = _retry_scope(
        [_task(51, "Legacy", linked=True)],
        perms={("agenttask", "view"), ("plannertask", "view")},
    )
    readers.return_value = (readers.return_value[0], {51: 77}, {77: "Current", 51: "Other"})
    context = await scope["_analysis_retry_context"](NS(), row, display, origin_url="/analytics/1127")
    assert context["task_labels"] == []
    assert [(task["name"], task["url"]) for task in context["task_links"]] == [
        ("Current", "/tasks/77?return_to=/analytics/1127"),
        ("Other", "/tasks/51?return_to=/analytics/1127"),
    ]


@pytest.mark.asyncio
async def test_unlinked_generated_default_is_label_not_link():
    scope, row, display, readers = _retry_scope(
        [_task(52, "daily-analyze", linked=False)],
        perms={("agenttask", "view"), ("plannertask", "view")},
    )

    context = await scope["_analysis_retry_context"](NS(), row, display, origin_url="/analytics/1127")

    assert context["task_links"] == []
    assert context["task_labels"] == [{"id": 52, "name": "daily-analyze", "linked": False}]


@pytest.mark.asyncio
async def test_linked_but_inaccessible_or_unmapped_task_is_label():
    scope, row, display, readers = _retry_scope(
        [_task(53, "Private analysis", linked=True)],
        perms={("agenttask", "view")},
    )

    context = await scope["_analysis_retry_context"](NS(), row, display, origin_url="/analytics/1127")

    assert context["task_links"] == []
    assert context["task_labels"][0]["name"] == "Private analysis"
    readers.assert_awaited_once_with(7, 2939, source_is_active=True, can_open=False)

    scope, row, display, readers = _retry_scope(
        [_task(53, "Private analysis", linked=True)],
        perms={("agenttask", "view"), ("plannertask", "view")},
    )

    context = await scope["_analysis_retry_context"](NS(), row, display, origin_url="/analytics/1127")

    assert context["task_links"] == []
    assert context["task_labels"][0]["name"] == "Private analysis"


@pytest.mark.asyncio
async def test_without_agenttask_view_no_task_entries_at_all():
    scope, row, display, manager = _retry_scope(
        [_task(51, "Daily analysis", linked=True)],
        perms=set(),
    )

    context = await scope["_analysis_retry_context"](NS(), row, display, origin_url="/analytics/1127")

    assert context["task_links"] == []
    assert context["task_labels"] == []
    manager.assert_not_awaited()


def test_backfill_fills_title_and_text_even_when_media_metadata_present():
    from datetime import datetime, timezone

    from app.services.ai.analysis_render import attachment_evidence, backfill_evidence_from_collected

    scope = _functions("_backfill_post_evidence_from_collected")
    item = NS(
        source_id=2939,
        content_hash="h1",
        author={"name": "Анна Стрижова"},
        attachments=[],
        published_at=datetime(2026, 11, 26, 14, 26, tzinfo=timezone.utc),
        metrics={},
        text="Заголовок поста\nТело поста с деталями",
    )

    class _Query:
        def filter(self, **_kwargs):
            return self

        async def all(self):
            return [item]

    collected_filter = Mock(return_value=_Query())
    scope.update(
        CollectedItem=NS(objects=NS(filter=collected_filter)),
        attachment_evidence=attachment_evidence,
        backfill_evidence_from_collected=backfill_evidence_from_collected,
        tenant_scope=lambda _tenant_id: nullcontext(),
    )
    ev = {
        "content_hash": "h1",
        "source_id": 2939,
        "media_urls": ["https://example.test/photo.jpg"],
        "author_name": "Анна Стрижова",
        "published_at": "2026-11-26T14:26:58+00:00",
    }
    display = {"post_evidence": [ev]}

    import asyncio as _asyncio

    _asyncio.run(scope["_backfill_post_evidence_from_collected"](display, 1))

    collected_filter.assert_called_once()
    assert ev["title"] == "Заголовок поста"
    assert ev["text"] == "Тело поста с деталями"


def _detail_env():
    spec = importlib.util.spec_from_file_location("p16_t06_render", ROOT / "app/services/ai/analysis_render.py")
    projection = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(projection)
    env = Environment(
        loader=ChoiceLoader(
            [
                DictLoader(
                    {"web/base.html": "{% block page_actions %}{% endblock %}{% block content %}{% endblock %}"}
                ),
                FileSystemLoader(ROOT / "app/web/templates"),
            ]
        ),
        autoescape=select_autoescape(("html",)),
    )
    env.filters["human_dt"] = lambda value, **_kwargs: str(value or "")
    env.filters["ui_label"] = str
    return env, projection


def _render_detail(retry):
    env, projection = _detail_env()
    return env.get_template("web/analytics_detail.html").render(
        analysis=NS(id=1127, source_id=2939, analysis_date=None, llm_model=None),
        display=projection.render_analysis({"analysis_summary": "Saved explanation"}),
        retry=retry,
        back_url="/analytics",
        back_label="К списку анализов",
        chain_url=None,
        platform_name="VK",
        window_start=None,
        analyzed_at=None,
        topics=[],
        vk_reactions=False,
    )


def test_detail_template_links_only_real_task_links_and_labels_schedules():
    html = _render_detail(
        {
            "task_links": [{"id": 51, "name": "Daily analysis", "url": "/tasks/77"}],
            "task_labels": [{"id": 52, "name": "daily-analyze"}],
            "blocking": [],
        }
    )
    assert 'href="/tasks/77"' in html
    assert "daily-analyze" in html
    assert 'href="/tasks/52"' not in html
    assert "Расписание:" in html


def test_detail_template_single_schedule_label_has_no_dead_link_or_button():
    html = _render_detail(
        {
            "task_links": [],
            "task_labels": [{"id": 52, "name": "daily-analyze"}],
            "blocking": [],
        }
    )
    assert "daily-analyze" in html
    assert 'href="/tasks/52"' not in html
    assert "Задача · daily-analyze" not in html
