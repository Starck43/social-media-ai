"""P22-T54: Fullscreen task results modal for chronological conclusions and collected posts."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from jinja2 import Environment, FileSystemLoader

__source_only__ = True


def _private_task(**values):
    return NS(visibility="private", owner_user_id=7, **values)


def _make_item(**overrides):
    defaults = {
        "id": 1,
        "tenant_id": 1,
        "source_id": 10,
        "external_id": "1001",
        "content_hash": "hash-1001",
        "platform": "vk",
        "content_type": "post",
        "published_at": datetime(2026, 4, 1, 9, 30, tzinfo=timezone.utc),
        "created_at": datetime(2026, 4, 1, 9, 31, tzinfo=timezone.utc),
        "text": "Заголовок новости\nПодробный текст публикации о событии и деталях.",
        "author": {"name": "Анна Стрижова"},
        "permalink": "https://vk.com/wall-1_1001",
        "metrics": {"reactions": 12, "comments": 3, "views": 140},
        "attachments": [
            {"type": "photo", "url": "https://sun9-1.userapi.com/photo1.jpg?size=1280"},
            {"type": "video", "poster": "https://sun9-1.userapi.com/vid1.jpg", "page": "https://vk.com/video-1_1"},
            {"type": "audio", "url": "https://cdn.example.com/audio.mp3"},
        ],
    }
    defaults.update(overrides)
    return NS(**defaults)


def test_collected_item_to_evidence_and_backfill():
    from app.services.ai.analysis_render import (
        backfill_evidence_from_collected,
        collected_item_to_evidence,
        split_post_title_and_body,
    )

    title, body = split_post_title_and_body("Первая строка\nВторая строка\nТретья строка")
    assert title == "Первая строка"
    assert body == "Вторая строка\nТретья строка"

    item = _make_item()
    ev = collected_item_to_evidence(item, source_name="Анна Стрижова", platform="VK")
    assert ev["author_name"] == "Анна Стрижова"
    assert ev["title"] == "Заголовок новости"
    assert ev["text"] == "Подробный текст публикации о событии и деталях."
    assert ev["media_urls"] == ["https://sun9-1.userapi.com/photo1.jpg?size=1280"]
    assert len(ev["attachments"]) == 3
    assert ev["attachments"][1]["type"] == "video"
    assert ev["attachments"][1]["page"] == "https://vk.com/video-1_1"
    assert ev["attachments"][2]["type"] == "audio"
    assert ev["metrics"]["reactions"] == 12
    assert ev["source_name"] == "Анна Стрижова"
    assert ev["platform"] == "VK"

    # Legacy evidence missing media/text/author gets backfilled
    sparse = [
        {
            "source_id": 10,
            "content_hash": "hash-1001",
            "external_id": "1001",
            "permalink": "https://vk.com/wall-1_1001",
            "media_urls": [],
            "attachments": [],
        }
    ]
    backfill_evidence_from_collected(sparse, [item])
    assert sparse[0]["author_name"] == "Анна Стрижова"
    assert sparse[0]["title"] == "Заголовок новости"
    assert sparse[0]["text"] == "Подробный текст публикации о событии и деталях."
    assert sparse[0]["media_urls"] == ["https://sun9-1.userapi.com/photo1.jpg?size=1280"]


def test_safe_analytics_return_accepts_task_results():
    from app.web.analytics import _analysis_back_label, _safe_analytics_return

    assert _safe_analytics_return("/web/tasks/42/results") == "/web/tasks/42/results"
    assert _safe_analytics_return("/tasks/42/results?sort=desc") == "/tasks/42/results?sort=desc"
    assert _analysis_back_label("/web/tasks/42/results") == "К результатам задачи"
    assert _safe_analytics_return("https://evil.example/web/tasks/42/results") is None


class _FakeScalars:
    def __init__(self, rows):
        self._rows = list(rows)

    def __iter__(self):
        return iter(self._rows)

    def all(self):
        return list(self._rows)


class _FakeSession:
    def __init__(self, *, scalar_values=None, scalars_batches=None):
        self._scalar_values = list(scalar_values or [])
        self._scalars_batches = list(scalars_batches or [])

    async def scalar(self, *_args, **_kwargs):
        return self._scalar_values.pop(0) if self._scalar_values else None

    async def scalars(self, *_args, **_kwargs):
        batch = self._scalars_batches.pop(0) if self._scalars_batches else []
        return _FakeScalars(batch)


def _encrypted_snapshot(source_ids: list[int], *, step_op: str = "social.analyze", scenario_id: int | None = 5) -> str:
    from app.core.pii import encrypt_pii

    binding_names = [f"src_{sid}" for sid in source_ids]
    steps = [{"name": "collect", "operation": "social.collect", "bindings": binding_names}]
    if step_op == "social.analyze":
        steps.append(
            {
                "name": "analyze",
                "operation": "social.analyze",
                "inputs": {"posts": ["collect"]},
                "scenario_id": scenario_id,
            }
        )
    payload = {
        "plan": {
            "version": 1,
            "steps": steps,
            "bindings": [
                {
                    "name": f"src_{sid}",
                    "capability": "vk.posts.read",
                    "resource_id": sid,
                }
                for sid in source_ids
            ],
        },
        "resources": [
            {
                "capability_id": "vk.posts.read",
                "selection": {"kind": "social_source", "resource_id": sid},
            }
            for sid in source_ids
        ],
    }
    return encrypt_pii(json.dumps(payload))


def _patch_results_deps(monkeypatch, *, allowed_sources: set[int], plan_steps, can_analytics=True, can_digest=True):
    from app.integrations.task_resources import ResolutionIssue
    from app.services.planner.canonical_tasks import task_service
    from app.services.workspace import task_results_view as mod

    monkeypatch.setattr(mod, "has_permission", lambda *_a, **_k: True)
    monkeypatch.setattr(mod, "get_current_user", lambda: NS(id=7, is_active=True))
    monkeypatch.setattr(mod, "_may_view_scenario", lambda _role: True)

    async def _fake_project(rows, _session, _identity, authoritative=False):
        return [
            NS(
                id=r.id,
                title=r.title,
                description=r.description,
                status=r.status,
                priority=r.priority,
                visibility="private",
                due_at=None,
                due_date=None,
                version=1,
                owner_user_id=7,
                assignee_id=None,
                model_dump=lambda r=r: {
                    "id": r.id,
                    "title": r.title,
                    "description": r.description,
                    "status": r.status,
                    "priority": r.priority,
                    "visibility": "private",
                    "version": 1,
                },
            )
            for r in rows
        ]

    monkeypatch.setattr(task_service, "project_for_actor", _fake_project)
    monkeypatch.setattr(mod, "may_edit_plan", lambda *_a, **_k: _async_val(True))
    monkeypatch.setattr(mod, "_latest_definition", lambda _stored: (NS(steps=plan_steps), {"scenarios": {}}))

    def _fake_permits(_identity, resource, _action):
        if resource == "aianalytics":
            return can_analytics
        if resource == "digestrun":
            return can_digest
        return True

    async def _fake_resolve(_session, _identity, _cap, selection):
        if selection.resource_id in allowed_sources:
            return NS(resource_id=selection.resource_id)
        return ResolutionIssue.UNAVAILABLE

    monkeypatch.setattr(mod, "_permits", _fake_permits)
    monkeypatch.setattr(mod, "_resolve", _fake_resolve)


async def _async_val(value):
    return value


@pytest.mark.asyncio
async def test_task_results_payload_scenario_mode_chronological_and_merged_raw(monkeypatch):
    from app.services.workspace.task_results_view import build_task_results_payload

    plan_steps = [
        NS(name="collect", operation="social.collect", scenario_id=None),
        NS(name="analyze", operation="social.analyze", scenario_id=5),
    ]
    _patch_results_deps(monkeypatch, allowed_sources={10}, plan_steps=plan_steps)

    snap = _encrypted_snapshot([10])
    run1 = NS(
        id=1,
        effective_at=datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc),
        admitted_inputs_encrypted=snap,
        result={
            "artifacts": {
                "collect": [
                    {"kind": "collected", "id": 11, "source_ids": [10]},
                    {"kind": "collected", "id": 12, "source_ids": [10]},
                ],
                "analyze": [{"kind": "analysis", "id": 101, "source_ids": [10]}],
            }
        },
    )
    run2 = NS(
        id=2,
        effective_at=datetime(2026, 4, 2, 10, 0, tzinfo=timezone.utc),
        admitted_inputs_encrypted=snap,
        result={
            "artifacts": {
                "collect": [{"kind": "collected", "id": 13, "source_ids": [10]}],
                "analyze": [{"kind": "analysis", "id": 102, "source_ids": [10]}],
            }
        },
    )
    run3_unanalyzed = NS(
        id=3,
        effective_at=datetime(2026, 4, 3, 10, 0, tzinfo=timezone.utc),
        admitted_inputs_encrypted=snap,
        result={
            "artifacts": {
                "collect": [{"kind": "collected", "id": 14, "source_ids": [10]}],
            }
        },
    )

    item11 = _make_item(id=11, external_id="p11", content_hash="h11", text="Пост 11\nТекст 11")
    item12 = _make_item(
        id=12,
        external_id="p12",
        content_hash="h12",
        text="Пост 12 (не был в post_evidence)\nПолный текст 12",
        published_at=datetime(2026, 4, 1, 11, 0, tzinfo=timezone.utc),
    )
    item13 = _make_item(
        id=13,
        external_id="p13",
        content_hash="h13",
        text="Пост 13\nТекст 13",
        published_at=datetime(2026, 4, 2, 9, 0, tzinfo=timezone.utc),
    )
    item14 = _make_item(
        id=14,
        external_id="p14",
        content_hash="h14",
        text="Пост 14 без анализа",
        published_at=datetime(2026, 4, 3, 9, 0, tzinfo=timezone.utc),
    )

    a101 = NS(
        id=101,
        source_id=10,
        analysis_date=date(2026, 4, 1),
        created_at=datetime(2026, 4, 1, 10, 5, tzinfo=timezone.utc),
        summary_data={
            "analysis_title": "Вывод день 1",
            "analysis_summary": "Сводка за первый день",
            "sentiment_score": 0.78,
            "main_topics": ["Новости", "События"],
            "post_evidence": [
                {"source_id": 10, "content_hash": "h11", "external_id": "p11", "permalink": "https://vk.com/wall-1_11"}
            ],
            "content_statistics": {"total_posts": 2, "total_reactions": 15},
            "analysis_metadata": {"analysis_timestamp": "2026-04-01T10:05:00Z"},
        },
    )
    a102 = NS(
        id=102,
        source_id=10,
        analysis_date=date(2026, 4, 2),
        created_at=datetime(2026, 4, 2, 10, 5, tzinfo=timezone.utc),
        summary_data={
            "analysis_title": "Вывод день 2",
            "analysis_summary": "Сводка за второй день",
            "sentiment_score": 0.45,
            "post_evidence": [
                {"source_id": 10, "content_hash": "h13", "external_id": "p13", "permalink": "https://vk.com/wall-1_13"}
            ],
            "analysis_metadata": {"analysis_timestamp": "2026-04-02T10:05:00Z"},
        },
    )

    src = NS(id=10, name="Анна Стрижова", platform_id=1)
    plat = NS(id=1, name="VK", platform_type="vk")
    stored_rev = NS(revision=3)
    task_row = _private_task(
        id=7, tenant_id=1, title="Мониторинг Анны", description="", status="in_progress", priority="medium"
    )

    session_asc = _FakeSession(
        scalar_values=[stored_rev, "Анализ постов"],
        scalars_batches=[
            [run1, run2, run3_unanalyzed],
            [a101, a102],
            [item11, item12, item13, item14],
            [src],
            [plat],
        ],
    )
    payload_asc = await build_task_results_payload(session_asc, (1, 7, "owner"), task_row, sort="asc")
    assert payload_asc["mode"] == "analysis"
    assert [c["id"] for c in payload_asc["conclusions"]] == [102, 101]
    assert payload_asc["sort"] == "desc"
    assert payload_asc["conclusions"][1]["analytics_url"] == "/web/analytics/101?return_to=%2Fweb%2Ftasks%2F7%2Fresults"
    # Conclusion 101 includes backfilled p11 AND merged p12 from the same run
    assert [p["external_id"] for p in payload_asc["conclusions"][1]["raw_posts"]] == ["p12", "p11"]
    assert payload_asc["conclusions"][1]["raw_posts"][1]["title"] == "Пост 11"
    assert payload_asc["conclusions"][1]["raw_posts"][1]["media_urls"]
    # Run 3 collected item14 without analysis -> surfaced in unanalyzed_items
    assert [p["external_id"] for p in payload_asc["unanalyzed_items"]] == ["p14"]
    assert [s["kind"] for s in payload_asc["sections"]] == ["social_conclusions", "social_unanalyzed"]

    # Legacy asc requests also stay newest first
    session_desc = _FakeSession(
        scalar_values=[stored_rev, "Анализ постов"],
        scalars_batches=[
            [run1, run2, run3_unanalyzed],
            [a101, a102],
            [item11, item12, item13, item14],
            [src],
            [plat],
        ],
    )
    payload_desc = await build_task_results_payload(session_desc, (1, 7, "owner"), task_row, sort="desc")
    assert [c["id"] for c in payload_desc["conclusions"]] == [102, 101]


@pytest.mark.asyncio
async def test_task_results_payload_collect_only_chronological_and_dedup(monkeypatch):
    from app.services.workspace.task_results_view import build_task_results_payload

    plan_steps = [NS(name="collect", operation="social.collect", scenario_id=None)]
    _patch_results_deps(monkeypatch, allowed_sources={10}, plan_steps=plan_steps)

    snap = _encrypted_snapshot([10], step_op="social.collect", scenario_id=None)
    run1 = NS(
        id=10,
        effective_at=datetime(2026, 4, 1, 8, 0, tzinfo=timezone.utc),
        admitted_inputs_encrypted=snap,
        result={
            "artifacts": {
                "collect": [
                    {"kind": "collected", "id": 21, "source_ids": [10]},
                    {"kind": "collected", "id": 22, "source_ids": [10]},
                ]
            }
        },
    )
    run2 = NS(
        id=11,
        effective_at=datetime(2026, 4, 2, 8, 0, tzinfo=timezone.utc),
        admitted_inputs_encrypted=snap,
        result={
            "artifacts": {
                "collect": [
                    {"kind": "collected", "id": 22, "source_ids": [10]},
                    {"kind": "collected", "id": 23, "source_ids": [10]},
                ]
            }
        },
    )
    c21 = _make_item(
        id=21, external_id="c21", content_hash="ch21", published_at=datetime(2026, 4, 1, 7, 0, tzinfo=timezone.utc)
    )
    c22 = _make_item(
        id=22, external_id="c22", content_hash="ch22", published_at=datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc)
    )
    c23 = _make_item(
        id=23, external_id="c23", content_hash="ch23", published_at=datetime(2026, 4, 2, 7, 0, tzinfo=timezone.utc)
    )
    src = NS(id=10, name="Канал", platform_id=2)
    plat = NS(id=2, name="Telegram", platform_type="telegram")
    task_row = _private_task(id=8, tenant_id=1, title="Сбор TG", description="", status="todo", priority="low")

    session = _FakeSession(
        scalar_values=[NS(revision=1)],
        scalars_batches=[[run1, run2], [c23, c21, c22], [src], [plat]],
    )
    payload = await build_task_results_payload(session, (1, 7, "owner"), task_row, sort="asc")
    assert payload["mode"] == "collection"
    assert payload["mode_label"] == "Только сбор публикаций"
    assert [p["external_id"] for p in payload["collected_items"]] == ["c23", "c22", "c21"]
    assert payload["sections"] == [
        {"kind": "social_collection", "title": "Собранные публикации", "items": payload["collected_items"]}
    ]


@pytest.mark.asyncio
async def test_task_results_payload_filters_unauthorized_sources(monkeypatch):
    from app.services.workspace.task_results_view import build_task_results_payload

    plan_steps = [
        NS(name="collect", operation="social.collect", scenario_id=None),
        NS(name="analyze", operation="social.analyze", scenario_id=5),
    ]
    # Actor may view source 10 only; source 99 is denied
    _patch_results_deps(monkeypatch, allowed_sources={10}, plan_steps=plan_steps)

    snap = _encrypted_snapshot([10, 99])
    run1 = NS(
        id=1,
        effective_at=datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc),
        admitted_inputs_encrypted=snap,
        result={
            "artifacts": {
                "collect": [
                    {"kind": "collected", "id": 11, "source_ids": [10]},
                    {"kind": "collected", "id": 99, "source_ids": [99]},
                ],
                "analyze": [
                    {"kind": "analysis", "id": 101, "source_ids": [10]},
                    {"kind": "analysis", "id": 999, "source_ids": [99]},
                ],
            }
        },
    )
    a101 = NS(
        id=101, source_id=10, analysis_date=date(2026, 4, 1), created_at=None, summary_data={"analysis_summary": "OK"}
    )
    c11 = _make_item(id=11, source_id=10, external_id="ok11", content_hash="h11")
    src = NS(
        id=10,
        name="Разрешённый",
        platform_id=1,
        source_type="group",
        external_id="private-selector",
        params={"query": "query-that-is-not-a-display-name", "grant_id": 81},
    )
    plat = NS(id=1, name="VK", platform_type="vk")
    task_row = _private_task(
        id=9, tenant_id=1, title="Проверка прав", description="", status="in_progress", priority="high"
    )

    session = _FakeSession(
        scalar_values=[NS(revision=1), "Сценарий"],
        scalars_batches=[[run1], [a101], [c11], [src], [plat]],
    )
    payload = await build_task_results_payload(session, (1, 7, "member"), task_row, sort="asc")
    assert payload["has_denied_artifacts"] is True
    assert [c["id"] for c in payload["conclusions"]] == [101]
    assert [p["external_id"] for p in payload["collected_items"]] == ["ok11"]
    assert payload["task"]["source_names"] == ["Разрешённый"]
    assert payload["task"]["sources"] == [
        {"name": "Разрешённый", "source_type": "group", "source_type_label": "Группа"}
    ]


@pytest.mark.asyncio
async def test_task_results_route_partial_standalone_and_errors(monkeypatch):
    from starlette.middleware.sessions import SessionMiddleware

    from app.services.planner.tasks import PlannerUnavailable
    from app.services.workspace import task_results_view
    from app.web import task_surface

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret")
    app.include_router(task_surface.router, prefix="/web")

    rendered = []

    def _fake_render(request, name, status_code=200, **extra):
        from fastapi.responses import HTMLResponse

        rendered.append((name, extra.get("is_partial"), extra.get("sort")))
        return HTMLResponse(
            f"tpl={name};partial={extra.get('is_partial')};sort={extra.get('sort')}", status_code=status_code
        )

    async def _fake_payload(task_id: int, *, sort: str = "asc"):
        if task_id == 403:
            raise PermissionError("denied")
        if task_id == 404:
            raise PlannerUnavailable("missing")
        return {"task": {"id": task_id}, "sort": sort, "mode": "collection"}

    monkeypatch.setattr(task_surface, "render", _fake_render)
    monkeypatch.setattr(task_results_view, "task_results_payload", _fake_payload)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test.local") as client:
        r_partial = await client.get("/web/tasks/15/results?partial=1&sort=desc")
        assert r_partial.status_code == 200
        assert "tpl=web/_task_results_content.html;partial=True;sort=desc" in r_partial.text

        r_full = await client.get("/web/tasks/15/results")
        assert r_full.status_code == 200
        assert "tpl=web/task_results_page.html;partial=False;sort=desc" in r_full.text

        r_403 = await client.get("/web/tasks/403/results")
        assert r_403.status_code == 403

        r_404 = await client.get("/web/tasks/404/results")
        assert r_404.status_code == 404


def test_templates_render_results_modal_conclusions_raw_drawer_and_collect_only():
    from app.web.result_answers import describe

    templates_dir = Path(__file__).resolve().parents[2] / "app/web/templates"
    env = Environment(loader=FileSystemLoader(templates_dir), autoescape=True)
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    env.globals["static_v"] = lambda path: f"/static/{path}"
    env.globals["csrf_token"] = lambda: "csrf"
    env.filters["ui_label"] = lambda value: value

    post_rich = {
        "id": 1,
        "external_id": "post-1",
        "content_type": "post",
        "author_name": "Анна Стрижова",
        "permalink": "https://vk.com/wall-1_1",
        "parent_permalink": "https://vk.com/wall-1_0",
        "source_name": "Анна Стрижова",
        "platform": "VK",
        "published_at": "2026-04-01T10:00:00Z",
        "title": "Заголовок поста",
        "text": "Длинный текст публикации " + ("слово " * 45),
        "metrics": {"reactions": 10, "comments": 2, "views": 100},
        "attachments": [
            {
                "type": "image",
                "url": "https://sun9-1.userapi.com/p1.jpg",
                "status": "available",
                "label": "Изображение",
            },
            {
                "type": "video",
                "poster": "https://sun9-1.userapi.com/v1.jpg",
                "page": "https://vk.com/video-1_1",
                "status": "page_reference",
                "label": "Видео",
            },
            {"type": "audio", "url": "https://cdn.example.com/a1.mp3", "status": "available", "label": "Аудио"},
            {
                "type": "unknown",
                "url": None,
                "status": "unsupported_attachment",
                "label": "Вложение",
                "fallback_label": "Неподдерживаемое вложение",
            },
        ],
    }

    # 1. Scenario analysis template with expandable raw drawer
    analysis_html = env.get_template("web/_task_results_content.html").render(
        result_answer_view=describe,
        task={
            "id": 2,
            "title": "Мониторинг VK",
            "href": "/web/tasks/2",
            "edit_href": "/web/tasks/2?edit=1#task-editor-summary",
            "status": "in_progress",
            "status_label": "В работе",
            "scenario_name": "Мониторинг соцсетей",
            "platform_label": "VK",
            "source_names": ["Анна Стрижова"],
            "can_edit": True,
        },
        mode="analysis",
        mode_label="Анализ по сценарию",
        sort="asc",
        run_count=1,
        last_run_at="2026-04-01T10:05:00Z",
        has_denied_artifacts=False,
        conclusions=[
            {
                "id": 55,
                "display_title": "Ключевой вывод агента",
                "analysis_summary": "Анализ показал высокую активность.",
                "sentiment": {"score": 0.8},
                "overall_mood": "Позитивное",
                "main_topics": ["Афиша", "События"],
                "highlights": ["Высокий отклик аудитории"],
                "coverage": {"incomplete": False, "reasons": []},
                "content_statistics": {"total_posts": 1, "total_reactions": 10},
                "analytics_url": "/web/analytics/55?return_to=%2Fweb%2Ftasks%2F2%2Fresults",
                "analyzed_at": "2026-04-01T10:05:00Z",
                "window_start": "2026-04-01T00:00:00Z",
                "window_end": "2026-04-01T23:59:00Z",
                "platform_label": "VK",
                "source_name": "Анна Стрижова",
                "raw_posts": [post_rich],
                "raw_posts_count": 1,
            }
        ],
        digests=[],
        unanalyzed_items=[],
        collected_items=[],
        correspondence_groups=[],
    )
    assert "Ключевой вывод агента" in analysis_html
    assert "Результаты анализа" in analysis_html
    assert "Выводы агента" not in analysis_html
    assert "Смотреть собранный контент" in analysis_html
    assert "Публикации для ручного анализа" not in analysis_html
    assert "data-raw-posts-drawer" in analysis_html
    assert 'data-lightbox-src="https://sun9-1.userapi.com/p1.jpg"' in analysis_html
    assert 'href="https://vk.com/video-1_1"' in analysis_html
    assert 'src="https://sun9-1.userapi.com/v1.jpg"' in analysis_html
    assert "Смотреть видео ↗" not in analysis_html
    assert "<audio controls" in analysis_html
    assert "data-post-toggle" in analysis_html
    # T134 kept the analytics return URL in the payload and replaced the card link with answer actions.
    assert "/web/analytics/" not in analysis_html
    assert "data-answer-copy" in analysis_html
    assert "<template data-answer-text>Анализ показал высокую активность.</template>" in analysis_html

    # 2. Collect-only template with chronological posts
    collect_html = env.get_template("web/_task_results_content.html").render(
        task={
            "id": 3,
            "title": "Только сбор",
            "href": "/web/tasks/3",
            "edit_href": "/web/tasks/3?edit=1#task-editor-summary",
            "status": "in_progress",
            "status_label": "В работе",
            "scenario_name": "Только собрать публикации",
            "platform_label": "VK",
            "source_names": ["Анна Стрижова"],
            "can_edit": True,
        },
        mode="collection",
        mode_label="Только сбор публикаций",
        sort="asc",
        run_count=2,
        last_run_at="2026-04-02T10:05:00Z",
        has_denied_artifacts=False,
        conclusions=[],
        digests=[],
        unanalyzed_items=[],
        collected_items=[post_rich],
        correspondence_groups=[],
    )
    assert "Собранные публикации" in collect_html
    assert "Заголовок поста" in collect_html
    assert "data-media-gallery" in collect_html
    assert "Выводы агента" not in collect_html
    assert "Результаты анализа" not in collect_html

    # 3. Task hub includes fullscreen results modal + lightbox
    modal_html = env.get_template("web/_task_results_modal.html").render()
    assert "data-task-results-modal" in modal_html
    assert "data-results-modal-edit" in modal_html
    assert "data-results-lightbox" in modal_html

    # 4. Task item card wires title link to results modal and keeps Действия -> Изменить задачу
    card_html = env.get_template("web/_task_item_card.html").render(
        item={
            "id": 11,
            "title": "Сбор VK",
            "href": "/web/tasks/11",
            "status": "in_progress",
            "status_label": "В работе",
            "priority": "medium",
            "priority_label": "Обычный",
            "visibility_label": "Личная",
            "has_scenario": True,
            "scenario_name": "Мониторинг соцсетей",
            "delegable": False,
            "version": 1,
        },
        csrf="csrf",
    )
    assert 'href="/web/tasks/11/results"' in card_html
    assert 'data-task-results-open="/web/tasks/11/results"' in card_html
    assert 'data-task-quick-cmd="edit"' in card_html
    assert "Изменить задачу" in card_html


@pytest.mark.asyncio
async def test_run_allowed_sources_fails_closed_on_malformed_resource_entry(monkeypatch):
    from app.core.pii import encrypt_pii
    from app.services.workspace import task_results_view as mod

    plan_steps = [NS(name="collect", operation="social.collect", scenario_id=None)]
    _patch_results_deps(monkeypatch, allowed_sources={10}, plan_steps=plan_steps)

    malformed_payload = {
        "plan": {
            "version": 1,
            "steps": [{"name": "collect", "operation": "social.collect", "bindings": ["src_10"]}],
            "bindings": [{"name": "src_10", "capability": "vk.posts.read", "resource_id": 10}],
        },
        "resources": [
            {"capability_id": "vk.posts.read"},  # missing "selection" -> KeyError if unguarded
        ],
    }
    run = NS(
        id=50,
        effective_at=datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc),
        admitted_inputs_encrypted=encrypt_pii(json.dumps(malformed_payload)),
        result={"artifacts": {"collect": [{"kind": "collected", "id": 11, "source_ids": [10]}]}},
    )
    allowed = await mod._run_allowed_sources(_FakeSession(), run, (1, 7, "owner"), {})
    assert allowed == set()

    task_row = _private_task(id=9, tenant_id=1, title="Битый ресурс", description="", status="todo", priority="low")
    session = _FakeSession(scalar_values=[NS(revision=1)], scalars_batches=[[run]])
    payload = await mod.build_task_results_payload(session, (1, 7, "owner"), task_row, sort="asc")
    assert payload["collected_items"] == []
    assert payload["has_denied_artifacts"] is True


@pytest.mark.asyncio
async def test_run_allowed_sources_fails_closed_on_unknown_capability(monkeypatch):
    from app.core.pii import encrypt_pii
    from app.services.execution_plan_contracts import Binding
    from app.services.workspace import task_results_view as mod

    plan_steps = [NS(name="collect", operation="social.collect", scenario_id=None)]
    _patch_results_deps(monkeypatch, allowed_sources={10}, plan_steps=plan_steps)

    # Real Binding.selection() raises ExecutionPlanError("unsupported_capability")
    unknown_binding = Binding.model_construct(
        name="src_10",
        capability="removed.capability.read",
        resource_id=10,
        path=None,
        credential_pin=None,
    )
    monkeypatch.setattr(mod, "parse_execution_plan", lambda _raw: NS(bindings=(unknown_binding,)))

    snap_payload = {
        "plan": {"version": 1, "steps": [], "bindings": []},
        "resources": [
            {
                "capability_id": "removed.capability.read",
                "selection": {"kind": "social_source", "resource_id": 10},
            }
        ],
    }
    run = NS(
        id=51,
        effective_at=datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc),
        admitted_inputs_encrypted=encrypt_pii(json.dumps(snap_payload)),
        result={"artifacts": {"collect": [{"kind": "collected", "id": 11, "source_ids": [10]}]}},
    )
    allowed = await mod._run_allowed_sources(_FakeSession(), run, (1, 7, "owner"), {})
    assert allowed == set()

    task_row = _private_task(
        id=10, tenant_id=1, title="Неизвестная capability", description="", status="todo", priority="low"
    )
    session = _FakeSession(scalar_values=[NS(revision=1)], scalars_batches=[[run]])
    payload = await mod.build_task_results_payload(session, (1, 7, "owner"), task_row, sort="asc")
    assert payload["collected_items"] == []
    assert payload["has_denied_artifacts"] is True
