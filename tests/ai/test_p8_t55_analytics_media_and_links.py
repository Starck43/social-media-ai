"""P8-T55: Provider CDN media URLs, post card metadata, analytics links, and image stage batching/fallback."""

from __future__ import annotations

from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape
from starlette.requests import Request

from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.services.ai.analysis_render import (
    analysis_coverage,
    extract_post_evidence,
    render_analysis,
    safe_media_url,
)
from app.services.ai.analysis_stats import AnalysisStatsMixin
from app.services.task_results import _result_for_schedule
from app.types import ActionType

ROOT_DIR = Path(__file__).resolve().parents[2]
VK_SIGNED_PHOTO = "https://sun9-64.userapi.com/s/v1/ig2/photo.jpg?quality=95&cs=842x0&from=bu"
VKUSER_PHOTO = "https://sun9-7.vkuser.net/s/v1/ig2/photo2.jpg?cs=2"


def _render_detail(summary_data: dict) -> str:
    env = Environment(
        loader=ChoiceLoader(
            [
                DictLoader(
                    {"web/base.html": "{% block page_actions %}{% endblock %}{% block content %}{% endblock %}"}
                ),
                FileSystemLoader(ROOT_DIR / "app/web/templates"),
            ]
        ),
        autoescape=select_autoescape(("html",)),
    )
    env.filters["human_dt"] = lambda value, **_kwargs: str(value or "")
    env.filters["ui_label"] = str
    return env.get_template("web/analytics_detail.html").render(
        analysis=SimpleNamespace(id=1248, source_id=3190, analysis_date="2026-12-06", llm_model="deepseek-v4.1-flash"),
        display=render_analysis(summary_data),
        retry={"task_links": [{"url": "/tasks/2112", "name": "daily-analyze"}], "blocking": []},
        back_url="/analytics/group?days=all&axis=themes&value=test",
        back_label="К группе",
        chain_url=None,
        platform_name="VK",
        window_start="2026-12-06",
        analyzed_at="2026-12-06",
        topics=[],
        vk_reactions=True,
    )


def test_safe_media_url_and_post_evidence_preserve_vk_cdn_queries_and_metadata():
    assert safe_media_url(VK_SIGNED_PHOTO) == VK_SIGNED_PHOTO
    assert safe_media_url(VKUSER_PHOTO) == VKUSER_PHOTO
    assert safe_media_url("https://cdn.example.org/photo.jpg?sig=secret") is None
    assert safe_media_url("https://userapi.com.evil.example/photo.jpg?u=1") is None

    stats = AnalysisStatsMixin()._calculate_content_stats(
        [
            {
                "external_id": "-222588198_23",
                "platform": "vkontakte",
                "source_id": 3190,
                "tenant_id": 1,
                "date": datetime(2026, 12, 6, 15, 36, tzinfo=timezone.utc),
                "author": {"id": -222588198, "name": "Студия Интерьера"},
                "text": "Проект гостиной в светлых тонах",
                "permalink": "https://vk.com/wall-222588198_23",
                "reactions": 14,
                "comments": 2,
                "views": 410,
                "metric_availability": {"reactions": True, "comments": True, "views": True},
                "attachments": [
                    {"type": "image", "url": VK_SIGNED_PHOTO},
                    {"type": "video", "url": None},
                ],
            },
            {
                "external_id": "-222588198_24",
                "platform": "vkontakte",
                "source_id": 3190,
                "tenant_id": 1,
                "date": datetime(2026, 12, 6, 16, 0, tzinfo=timezone.utc),
                "text": "Второй пост с фото на vkuser.net",
                "permalink": "https://vk.com/wall-222588198_24",
                "attachments": [{"type": "image", "url": VKUSER_PHOTO}],
            },
        ]
    )
    evidence = stats["post_evidence"]
    assert len(evidence) == 2
    assert evidence[0]["media_urls"] == [VK_SIGNED_PHOTO]
    assert evidence[0]["author_name"] == "Студия Интерьера"
    assert evidence[0]["published_at"] == "2026-12-06T15:36:00+00:00"
    assert evidence[0]["metrics"] == {"reactions": 14, "comments": 2, "views": 410}
    assert "Проект гостиной" not in repr(evidence)

    html = _render_detail({"analysis_title": "Тест", "analysis_summary": "Сводка", "content_statistics": stats})
    # Jinja escapes '&' as '&amp;' inside attributes; unescape to assert the URL a browser resolves.
    rendered = unescape(html)
    assert f'src="{VK_SIGNED_PHOTO}"' in rendered
    assert f'src="{VKUSER_PHOTO}"' in rendered
    # Photos open in the in-page lightbox instead of a per-thumbnail link.
    assert f'data-lightbox-src="{VK_SIGNED_PHOTO}"' in rendered
    assert "data-lightbox-group" in html
    assert "Студия Интерьера" in html
    assert "реакц.: 14" in html
    assert "Видео без прямой ссылки" in html
    # The redundant "Ссылки на материалы" list was removed: the post cards below
    # already list every material, so the page must not repeat them.
    assert "Ссылки на материалы" not in html


def test_video_poster_and_audio_render_in_evidence_cards():
    video_url = "https://vk.com/video-5_7"
    audio_url = "https://psv4.userapi.com/s/v1/audio/a.mp3?extra=opaque"
    summary = {
        "analysis_title": "Тест",
        "analysis_summary": "Сводка",
        "content_statistics": {
            "post_evidence": [
                {
                    "external_id": "-5_7",
                    "content_type": "post",
                    "permalink": "https://vk.com/wall-5_7",
                    "attachments": [
                        {"type": "video", "url": None, "poster": VK_SIGNED_PHOTO, "page": video_url},
                        {"type": "audio", "url": audio_url, "page": "https://vk.com/audio-5_8"},
                        {"type": "audio", "url": None, "page": "https://vk.com/audio-5_9"},
                    ],
                }
            ]
        },
    }
    evidence = render_analysis(summary)["post_evidence"]
    # A video page and an audio file are evidence, not analyzable media URLs.
    assert evidence[0]["media_urls"] == []
    assert evidence[0]["attachments"][0] == {
        "type": "video",
        "url": None,
        "status": "page_reference",
        "label": "Видео",
        "fallback_label": None,
        "poster": VK_SIGNED_PHOTO,
        "page": video_url,
    }

    rendered = unescape(_render_detail(summary))
    assert f'src="{VK_SIGNED_PHOTO}"' in rendered
    assert f'href="{video_url}"' in rendered
    assert "Смотреть видео" in rendered
    assert f'<audio controls preload="none" src="{audio_url}"' in rendered
    assert 'href="https://vk.com/audio-5_9"' in rendered
    assert "Открыть аудио" in rendered


def test_audio_coverage_reason_is_visible():
    coverage = analysis_coverage(
        {"analysis_metadata": {"analysis_complete": False, "coverage_limits": ["audio_unanalysed"]}}
    )
    assert coverage["incomplete"] is True
    assert coverage["reasons"] == ["аудио во вложениях показано, но не проанализировано"]


def test_audio_gap_hashes_keep_audio_posts_out_of_coverage():
    from app.services.ai.analyzer import _audio_gap_hashes
    from app.services.ai.dedup import item_hash

    audio_message = {"external_id": "a", "text": "post", "attachments": [{"type": "audio_message", "url": None}]}
    direct_audio = {
        "external_id": "b",
        "text": "post",
        "attachments": [{"type": "audio", "url": "https://vk.com/audio-1_2"}],
    }
    plain = {"external_id": "c", "text": "post"}
    malformed = {"external_id": "d", "text": "post", "attachments": "not-a-list"}
    assert _audio_gap_hashes([audio_message, direct_audio, plain, malformed]) == {
        item_hash(audio_message),
        item_hash(direct_audio),
    }


def test_page_only_video_dispatches_no_media_and_leaves_no_gap():
    """A page/poster is not analyzable media on the whole analyzer path.

    `classify_content` drives every media stage in `AIAnalyzer`, so an empty
    image/video bucket means no provider media call is made for this post.
    `uncovered_attachment_items` and `_audio_gap_hashes` decide whether the
    post is withheld from coverage: neither may claim it.
    """
    from app.services.ai.analyzer import _audio_gap_hashes
    from app.services.ai.content_classifier import ContentClassifier

    item = {
        "external_id": "v",
        "platform": "vk",
        "text": "Пост о видео",
        "attachments": [
            {
                "type": "video",
                "url": None,
                "poster": VK_SIGNED_PHOTO,
                "page": "https://vk.com/video-5_7",
            }
        ],
    }
    classified = ContentClassifier.classify_content([item])
    assert classified["image"] == []
    assert classified["video"] == []
    assert classified["text"] == [item]
    assert ContentClassifier.uncovered_attachment_items([item]) == []
    assert _audio_gap_hashes([item]) == set()


async def test_backfill_matches_source_and_keeps_attachment_kinds(monkeypatch):
    import app.models
    from app.web.analytics import _backfill_post_evidence_from_collected

    class _Query:
        def __init__(self):
            self.filters = {}
            self.rows = []

        def filter(self, **kwargs):
            self.filters.update(kwargs)
            return self

        async def all(self):
            return self.rows

    query = _Query()
    monkeypatch.setattr(
        app.models,
        "CollectedItem",
        SimpleNamespace(objects=SimpleNamespace(filter=lambda **kwargs: query.filter(**kwargs))),
    )

    def row(source_id, author, attachments):
        return SimpleNamespace(
            content_hash="h1",
            source_id=source_id,
            author={"name": author},
            published_at=None,
            metrics={},
            text="",
            attachments=attachments,
        )

    query.rows = [
        row(
            2,
            "Чужой источник",
            [{"type": "photo", "url": "https://cdn.example.org/other.jpg"}],
        ),
        row(
            1,
            "Студия Интерьера",
            [
                {"type": "photo", "url": VK_SIGNED_PHOTO},
                {
                    "type": "video",
                    "url": None,
                    "poster": VK_SIGNED_PHOTO,
                    "page": "https://vk.com/video-5_7",
                },
                {"type": "audio", "url": None, "page": "https://vk.com/audio-5_8"},
            ],
        ),
    ]
    display = {"post_evidence": [{"content_hash": "h1", "source_id": 1, "media_urls": []}]}

    await _backfill_post_evidence_from_collected(display, 1)

    ev = display["post_evidence"][0]
    assert query.filters == {"content_hash__in": ["h1"], "source_id__in": [1]}
    assert ev["author_name"] == "Студия Интерьера"
    assert ev["media_urls"] == [VK_SIGNED_PHOTO]
    assert [att["type"] for att in ev["attachments"]] == ["image", "video", "audio"]
    assert ev["attachments"][1]["page"] == "https://vk.com/video-5_7"
    assert ev["attachments"][2]["page"] == "https://vk.com/audio-5_8"


async def test_task_result_forwards_vk_cdn_media_and_post_metadata(monkeypatch):
    import app.models

    row = SimpleNamespace(
        id=1248,
        source_id=3190,
        summary_data={
            "analysis_title": "Анализ постов дизайнеров",
            "analysis_summary": "Сводка по дизайнерам.",
            "source_metadata": {"source_id": 3190, "tenant_id": 1},
            "content_statistics": {
                "original_links": ["https://vk.com/wall-222588198_23"],
                "post_evidence": [
                    {
                        "external_id": "-222588198_23",
                        "content_type": "post",
                        "permalink": "https://vk.com/wall-222588198_23",
                        "published_at": "2026-12-06T15:36:00+00:00",
                        "author_name": "Студия Интерьера",
                        "metrics": {"reactions": 14, "comments": 2, "views": 410},
                        "source_id": 3190,
                        "tenant_id": 1,
                        "attachments": [
                            {"type": "image", "url": VK_SIGNED_PHOTO},
                            {
                                "type": "video",
                                "url": None,
                                "poster": VK_SIGNED_PHOTO,
                                "page": "https://vk.com/video-5_7",
                            },
                        ],
                    }
                ],
            },
        },
    )

    class _Query:
        def __init__(self, rows):
            self.rows = rows

        def filter(self, **_kw):
            return self

        def order_by(self, *_a):
            return self

        def limit(self, n):
            self.rows = self.rows[:n]
            return self

        async def first(self):
            return self.rows[0] if self.rows else None

        def __await__(self):
            async def _go():
                return self.rows

            return _go().__await__()

    field = SimpleNamespace(desc=lambda: "desc")
    monkeypatch.setattr(
        app.models,
        "AgentTask",
        SimpleNamespace(
            objects=SimpleNamespace(
                get=AsyncMock(
                    return_value=SimpleNamespace(
                        id=2112,
                        launch_job_id=2868,
                        last_status="ok",
                        name="daily-analyze",
                        job_type="analyze",
                        is_active=True,
                        cron_expr="0 9 * * *",
                        payload={},
                    )
                )
            )
        ),
    )
    monkeypatch.setattr(
        app.models,
        "Job",
        SimpleNamespace(
            id=field,
            objects=SimpleNamespace(
                filter=lambda **_kw: _Query(
                    [
                        SimpleNamespace(
                            id=2868,
                            status="done",
                            attempts=1,
                            result={
                                "items": 1,
                                "analyzed": 1,
                                "per_source": [{"source_id": 3190, "analytics_ids": [1248]}],
                            },
                        )
                    ]
                )
            ),
        ),
    )
    monkeypatch.setattr(
        app.models,
        "AIAnalytics",
        SimpleNamespace(id=field, objects=SimpleNamespace(filter=lambda **_kw: _Query([row]))),
    )
    user = SimpleNamespace(id=2, is_active=True)
    grants = frozenset((name, ActionType.VIEW) for name in ("agenttask", "source", "aianalytics"))
    with tenant_scope(1), permission_scope(user, member_grants=grants):
        res = await _result_for_schedule(await app.models.AgentTask.objects.get(id=2112), limit=5)

    ev = res["analyses"][0]["post_evidence"][0]
    assert ev["media_urls"] == [VK_SIGNED_PHOTO]
    assert ev["attachments"][1] == {
        "type": "video",
        "url": None,
        "status": "page_reference",
        "poster": VK_SIGNED_PHOTO,
        "page": "https://vk.com/video-5_7",
    }
    assert ev["author_name"] == "Студия Интерьера"
    assert ev["published_at"] == "2026-12-06T15:36:00+00:00"
    assert ev["metrics"] == {"reactions": 14, "comments": 2, "views": 410}


def test_analytics_return_urls_and_axis_urls_handle_web_and_root_prefixes():
    from app.web.analytics import _analysis_back_label, _safe_analytics_return

    for url in (
        "/analytics?days=all&group_by=themes",
        "/web/analytics?days=all&group_by=themes",
        "/analytics/group?days=all&axis=themes&value=Design",
        "/web/analytics/group?days=all&axis=themes&value=Design",
        "/analytics/1248?days=all",
        "/web/analytics/1248?days=all",
        "/tasks/2112",
        "/web/tasks/2112",
        "/sources/3190",
        "/web/sources/3190",
    ):
        assert _safe_analytics_return(url) == url

    assert _safe_analytics_return("https://evil.example/analytics") is None
    assert _analysis_back_label("/web/analytics/1248") == "К анализу"
    assert _analysis_back_label("/web/tasks/2112") == "К задаче"
    assert _analysis_back_label("/web/sources/3190") == "К источнику"


async def test_fetch_grouped_clears_stale_axis_params(monkeypatch):
    from app.web import analytics as analytics_mod

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/analytics",
        "query_string": b"days=all&group_by=entities&entity_type=person",
        "headers": [],
        "scheme": "http",
        "server": ("localhost", 80),
        "state": {},
        "session": {},
    }
    request = Request(scope)
    monkeypatch.setattr(analytics_mod, "_scoped_analytics_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "app.services.ai.grouping.group_analytics", AsyncMock(return_value={"axis": "entities", "groups": []})
    )
    grouped = await analytics_mod._fetch_grouped(None, None, False, 1, request)
    assert "entity_type=" not in grouped["axis_urls"]["themes"]
    assert "group_by=themes" in grouped["axis_urls"]["themes"]
    assert "group_by=entities" in grouped["axis_urls"]["entities"]


async def test_analyze_images_batches_and_falls_back_to_working_model():
    from app.services.ai.analyzer import AIAnalyzer

    analyzer = AIAnalyzer()
    bad_model = SimpleNamespace(id=5, name="Broken Nemotron", provider=SimpleNamespace(name="OpenRouter"))
    good_model = SimpleNamespace(id=11, name="DeepSeek 4.1 Flash", provider=SimpleNamespace(name="ZRO"))

    analyzer._get_llm_model = AsyncMock(return_value=bad_model)
    image_items = [
        {"external_id": f"p{i}", "text": "post", "media_url": f"https://sun9-1.userapi.com/p{i}.jpg?cs=1"}
        for i in range(8)
    ]

    bad_client = SimpleNamespace(analyze=AsyncMock(side_effect=RuntimeError("timeout")))
    good_client = SimpleNamespace(
        analyze=AsyncMock(
            return_value={
                "request": {"model": "deepseek-v4.1-flash", "provider": "zro", "prompt": "p"},
                "response": {"usage": {"prompt_tokens": 100, "completion_tokens": 30}},
                "parsed": {"summary": "Дизайнерские проекты"},
            }
        )
    )

    def _create(model):
        if model.id == 5:
            raise ValueError("Cannot decrypt secret")
        return good_client

    fake_mgr = SimpleNamespace(capability_candidates=AsyncMock(return_value=[good_model]))
    with (
        patch("app.models.managers.llm_model_manager.LLMModelManager", return_value=fake_mgr),
        patch("app.services.ai.analyzer.LLMClientFactory.create", side_effect=_create),
    ):
        result = await analyzer._analyze_images(image_items, None, "VK")

    assert result is not None
    assert analyzer.reported_errors == 0
    # 8 URLs sampled down to MAX_MEDIA_SAMPLE_URLS (6) and batched in 2 chunks of 3
    assert good_client.analyze.await_count == 2
    assert len(result["parsed"]["summary"]) > 0
    # 6 items succeeded, 2 remaining items stay honestly unsubmitted
    assert len(result["_unsubmitted_media_hashes"]) == 2
