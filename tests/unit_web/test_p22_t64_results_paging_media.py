"""Unit and Chromium browser tests for P22-T64: paged results posts, video player, and media slider."""

from __future__ import annotations

__source_only__ = True

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from httpx import ASGITransport, AsyncClient
from jinja2 import Environment, FileSystemLoader, select_autoescape
from playwright.sync_api import expect, sync_playwright

from app.services.collection.adapters.vk import VKCollectionAdapter
from app.services.social.vk_client import VKClient
from app.services.workspace import task_results_view
from app.web import task_surface

ROOT = Path(__file__).resolve().parents[2]


def _templates() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(ROOT / "app" / "web" / "templates")),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["ui_label"] = lambda value: value
    env.filters["urlencode"] = lambda value: quote(str(value), safe="")
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    return env


def _make_post(idx: int, *, with_media: bool = False, long_text: bool = False) -> dict:
    text = ("Длинный текст публикации " * 15).strip() if long_text else f"Текст публикации #{idx}"
    attachments = []
    if with_media:
        attachments = [
            {"type": "image", "url": "https://img.test/photo-1.jpg", "status": "available", "label": "Изображение"},
            {"type": "image", "url": "https://img.test/photo-2.jpg", "status": "available", "label": "Изображение"},
            {
                "type": "video",
                "poster": "https://img.test/vid-poster.jpg",
                "page": "https://vk.com/video-1_99",
                "status": "page_reference",
                "label": "Видео",
            },
            {
                "type": "video",
                "url": "https://cdn.test/clip.mp4",
                "poster": "https://img.test/mp4-poster.jpg",
                "status": "available",
                "label": "Видео",
            },
        ]
    return {
        "id": 1000 + idx,
        "source_id": 5,
        "external_id": f"5_{idx}",
        "author_name": f"Автор {idx}",
        "permalink": f"https://vk.com/wall5_{idx}",
        "published_at": f"2026-12-01 10:{idx % 60:02d}",
        "text": text,
        "metrics": {"reactions": idx, "comments": 0, "views": 100 + idx},
        "reaction_people": [],
        "saved_comments": [],
        "can_lazy_reactions": False,
        "can_lazy_comments": False,
        "attachments": attachments,
    }


def _sample_payload(count: int = 25) -> dict:
    posts = [_make_post(i) for i in range(1, count + 1)]
    return {
        "task": {"id": 2, "title": "Тестовая задача", "href": "/web/tasks/2", "can_edit": True},
        "mode": "analysis",
        "can_delete_results": False,
        "can_delete_collected": False,
        "conclusions": [{"id": 77, "raw_posts": posts[:12]}],
        "digests": [{"id": 88, "raw_posts": posts[:15]}],
        "unanalyzed_items": posts[:11],
        "collected_items": posts,
    }


def test_slice_task_results_posts_covers_all_list_kinds_and_errors():
    payload = _sample_payload(25)

    p1 = task_results_view.slice_task_results_posts(payload, list_kind="conclusion", ref_id=77, offset=0, limit=10)
    assert [p["id"] for p in p1["posts"]] == [1001 + i for i in range(10)]
    assert p1["start_index"] == 0
    assert p1["next_offset"] == 10
    assert p1["remaining_posts"] == 2
    assert p1["has_more"] is True
    assert p1["evidence_group_prefix"] == "conclusion-77-"
    assert p1["show_source_badge"] is False

    p2 = task_results_view.slice_task_results_posts(payload, list_kind="conclusion", ref_id=77, offset=10, limit=10)
    assert [p["id"] for p in p2["posts"]] == [1011, 1012]
    assert p2["remaining_posts"] == 0
    assert p2["has_more"] is False

    d1 = task_results_view.slice_task_results_posts(payload, list_kind="digest", ref_id=88, offset=5, limit=10)
    assert len(d1["posts"]) == 10
    assert d1["remaining_posts"] == 0
    assert d1["evidence_group_prefix"] == "digest-88-"
    assert d1["show_source_badge"] is True

    u1 = task_results_view.slice_task_results_posts(payload, list_kind="unanalyzed", offset=10, limit=10)
    assert len(u1["posts"]) == 1
    assert u1["evidence_group_prefix"] == "unanalyzed-"

    c1 = task_results_view.slice_task_results_posts(payload, list_kind="collected", offset=10, limit=10)
    assert len(c1["posts"]) == 10
    assert c1["remaining_posts"] == 5
    assert c1["has_more"] is True

    with pytest.raises(ValueError):
        task_results_view.slice_task_results_posts(payload, list_kind="conclusion", ref_id=None)
    with pytest.raises(LookupError):
        task_results_view.slice_task_results_posts(payload, list_kind="conclusion", ref_id=9999)
    with pytest.raises(ValueError):
        task_results_view.slice_task_results_posts(payload, list_kind="collected", offset=-1, limit=10)
    with pytest.raises(ValueError):
        task_results_view.slice_task_results_posts(payload, list_kind="collected", offset=0, limit=51)


@pytest.mark.asyncio
async def test_task_results_posts_route_returns_numbered_items_sentinel_and_errors(monkeypatch):
    from starlette.middleware.sessions import SessionMiddleware

    from app.services.planner.tasks import PlannerUnavailable

    env = _templates()
    payload = _sample_payload(25)

    async def _fake_page(task_id: int, *, list_kind, ref_id=None, offset=0, limit=10, sort="desc"):  # noqa: ARG001
        if task_id == 403:
            raise PermissionError("denied")
        if task_id == 404:
            raise PlannerUnavailable("missing")
        return task_results_view.slice_task_results_posts(
            payload, list_kind=list_kind, ref_id=ref_id, offset=offset, limit=limit
        )

    def _fake_render(request, name, status_code=200, **extra):  # noqa: ARG001
        return HTMLResponse(env.get_template(name).render(**extra), status_code=status_code)

    monkeypatch.setattr(task_results_view, "task_results_posts_page", _fake_page)
    monkeypatch.setattr(task_surface, "render", _fake_render)

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret")
    app.include_router(task_surface.router, prefix="/web")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test.local") as client:
        r_mid = await client.get("/web/tasks/2/results/posts?list=collected&offset=10&limit=10")
        assert r_mid.status_code == 200
        assert ">11<" in r_mid.text
        assert ">20<" in r_mid.text
        assert "data-posts-next-sentinel" in r_mid.text
        assert 'data-posts-remaining="5"' in r_mid.text
        assert "offset=20&amp;limit=10" in r_mid.text

        r_last = await client.get("/web/tasks/2/results/posts?list=collected&offset=20&limit=10")
        assert r_last.status_code == 200
        assert ">21<" in r_last.text
        assert ">25<" in r_last.text
        assert "data-posts-next-sentinel" not in r_last.text

        r_403 = await client.get("/web/tasks/403/results/posts?list=collected&offset=0&limit=10")
        assert r_403.status_code == 403

        r_404 = await client.get("/web/tasks/404/results/posts?list=collected&offset=0&limit=10")
        assert r_404.status_code == 404


def test_safe_vk_player_url_allowlist():
    assert (
        task_results_view._safe_vk_player_url("https://vk.com/video_ext.php?oid=-1&id=99&hash=abc")
        == "https://vk.com/video_ext.php?oid=-1&id=99&hash=abc"
    )
    assert (
        task_results_view._safe_vk_player_url("https://vkvideo.ru/video_ext.php?oid=123&id=456&hd=2")
        == "https://vkvideo.ru/video_ext.php?oid=123&id=456&hd=2"
    )
    for bad in (
        None,
        "",
        "http://vk.com/video_ext.php?oid=-1&id=99",
        "https://evil.com/video_ext.php?oid=-1&id=99",
        "https://vk.com/video-1_99",
        "https://vk.com/video_ext.php?oid=-1",
        "https://user:pass@vk.com/video_ext.php?oid=-1&id=99",
        "https://vk.com/video_ext.php?oid=-1&id=99#frag",
        "https://vk.com:8443/video_ext.php?oid=-1&id=99",
    ):
        assert task_results_view._safe_vk_player_url(bad) is None


@pytest.mark.asyncio
async def test_vk_adapter_fetch_video_player_calls_video_get():
    platform = SimpleNamespace(
        platform_type="vk",
        name="VK",
        params={"api_base_url": "https://api.vk.com/method", "api_version": "5.199"},
    )
    client = VKClient(platform)
    client._access_token = "tok"
    client._fetch_page = AsyncMock(
        return_value={
            "response": {
                "items": [{"id": 99, "owner_id": -1, "player": "https://vk.com/video_ext.php?oid=-1&id=99&hash=h"}]
            }
        }
    )
    adapter = VKCollectionAdapter(client)

    player = await adapter.fetch_video_player(owner_id=-1, video_id=99)
    assert player == "https://vk.com/video_ext.php?oid=-1&id=99&hash=h"
    client._fetch_page.assert_awaited_once()
    method, params = client._fetch_page.call_args[0]
    assert method == "video.get"
    assert params["videos"] == "-1_99"


@pytest.mark.asyncio
async def test_resolve_task_post_video_player_and_route(monkeypatch):
    from starlette.middleware.sessions import SessionMiddleware

    from app.services.planner.tasks import PlannerUnavailable

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def begin(self):
            return self

    post = _make_post(1, with_media=True)
    payload = {
        "conclusions": [{"id": 77, "raw_posts": [post]}],
        "digests": [],
        "collected_items": [],
    }
    monkeypatch.setattr(task_results_view, "async_session_maker", lambda: _FakeSession())
    monkeypatch.setattr(
        task_results_view,
        "task_service",
        SimpleNamespace(
            action_actor=AsyncMock(return_value=(1, 10, "member")),
            _task=AsyncMock(return_value=SimpleNamespace(id=2, tenant_id=1)),
        ),
    )
    monkeypatch.setattr(task_results_view, "_permits", lambda *args, **kwargs: True)
    monkeypatch.setattr(task_results_view, "build_task_results_payload", AsyncMock(return_value=payload))
    monkeypatch.setattr(
        task_results_view,
        "_resolve_vk_source_access",
        AsyncMock(
            return_value=(
                SimpleNamespace(token="t"),
                SimpleNamespace(platform=SimpleNamespace(platform_type="vk")),
                None,
            )
        ),
    )

    with (
        patch("app.services.social.vk_task_access.vk_task_access_scope") as scope_mock,
        patch("app.services.social.factory.get_social_client", return_value=SimpleNamespace()),
        patch.object(
            VKCollectionAdapter,
            "fetch_video_player",
            AsyncMock(return_value="https://vk.com/video_ext.php?oid=-1&id=99&hash=abc"),
        ),
    ):
        scope_mock.return_value.__enter__ = lambda *a: None
        scope_mock.return_value.__exit__ = lambda *a: False
        ok_res = await task_results_view.resolve_task_post_video_player(
            2, source_id=5, external_id="5_1", video="-1_99"
        )
    assert ok_res == {
        "status": "ok",
        "player": "https://vk.com/video_ext.php?oid=-1&id=99&hash=abc",
        "page": "https://vk.com/video-1_99",
    }

    with pytest.raises(LookupError):
        await task_results_view.resolve_task_post_video_player(2, source_id=5, external_id="5_1", video="-1_404")

    # Route test
    async def _fake_resolve(task_id: int, *, source_id: int, external_id: str, video: str):
        if task_id == 403:
            raise PermissionError("denied")
        if task_id == 404:
            raise PlannerUnavailable("missing")
        if video == "-1_999":
            return {"status": "unavailable", "page": "https://vk.com/video-1_999", "message": "fallback"}
        return {
            "status": "ok",
            "player": "https://vk.com/video_ext.php?oid=-1&id=99&hash=xyz",
            "page": "https://vk.com/video-1_99",
        }

    monkeypatch.setattr(task_results_view, "resolve_task_post_video_player", _fake_resolve)
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret")
    app.include_router(task_surface.router, prefix="/web")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test.local") as client:
        r_ok = await client.get("/web/tasks/2/results/video?source_id=5&external_id=5_1&video=-1_99")
        assert r_ok.status_code == 200
        assert r_ok.json()["status"] == "ok"

        r_unavail = await client.get("/web/tasks/2/results/video?source_id=5&external_id=5_1&video=-1_999")
        assert r_unavail.status_code == 200
        assert r_unavail.json()["status"] == "unavailable"

        r_403 = await client.get("/web/tasks/403/results/video?source_id=5&external_id=5_1&video=-1_99")
        assert r_403.status_code == 403

        r_404 = await client.get("/web/tasks/404/results/video?source_id=5&external_id=5_1&video=-1_99")
        assert r_404.status_code == 404


def test_modal_lazy_paging_and_unified_photo_video_slider_in_chromium():
    env = _templates()
    posts = [_make_post(i, with_media=(i == 1), long_text=(i == 15)) for i in range(1, 26)]
    conclusion = {
        "id": 77,
        "display_title": "Вывод по материалам",
        "analysis_summary": "Краткая сводка",
        "content_statistics": {"total_posts": 25},
        "sentiment": {"score": 0.9},
        "coverage": {"incomplete": False, "reasons": []},
        "analyzed_at": "сегодня, 12:00",
        "platform_label": "VK",
        "source_name": "Тест",
        "analytics_url": "/web/analytics/77",
        "raw_posts": posts,
        "raw_posts_count": 25,
    }
    full_partial = env.get_template("web/_task_results_content.html").render(
        task={"id": 2, "title": "Тестовая задача", "href": "/web/tasks/2", "can_edit": True},
        mode="analysis",
        mode_label="Анализ по сценарию",
        conclusions=[conclusion],
        digests=[],
        collected_items=[],
        unanalyzed_items=[],
        run_count=1,
    )
    payload = {"task": {"id": 2}, "mode": "analysis", "conclusions": [conclusion]}
    page2_html = env.get_template("web/_post_evidence_items.html").render(
        **task_results_view.slice_task_results_posts(payload, list_kind="conclusion", ref_id=77, offset=10, limit=10)
    )
    page3_html = env.get_template("web/_post_evidence_items.html").render(
        **task_results_view.slice_task_results_posts(payload, list_kind="conclusion", ref_id=77, offset=20, limit=10)
    )

    css = "\n".join((ROOT / "app/static/css" / f).read_text() for f in ("theme.css", "ui.css", "task-results.css"))
    modal_html = env.get_template("web/_task_results_modal.html").render()
    js = (ROOT / "app/static/js/task-results-modal.js").read_text()
    host_html = (
        f'<!doctype html><html><head><meta charset="utf-8"><style>{css}</style></head>'
        f'<body class="ui-shell"><a id="opener" href="/web/tasks/2/results" data-task-results-open="/web/tasks/2/results">Результаты</a>'
        f"{modal_html}<script>{js}</script></body></html>"
    )

    # Minimal valid SVG so image onload fires cleanly without external network.
    tiny_svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="80" height="60">'
        b'<rect width="80" height="60" fill="#0284c7"/></svg>'
    )
    video_calls = []
    video_unavailable = {"flag": False}

    def route_handler(route):
        url = route.request.url
        if "img.test/" in url:
            route.fulfill(status=200, content_type="image/svg+xml", body=tiny_svg)
            return
        if "/web/tasks/2/results/posts" in url:
            if "offset=10" in url:
                route.fulfill(status=200, content_type="text/html", body=page2_html)
            else:
                route.fulfill(status=200, content_type="text/html", body=page3_html)
            return
        if "/web/tasks/2/results/video" in url:
            video_calls.append(url)
            if video_unavailable["flag"]:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {"status": "unavailable", "page": "https://vk.com/video-1_99", "message": "Нет доступа"}
                    ),
                )
            else:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"status": "ok", "player": "https://vk.com/video_ext.php?oid=-1&id=99&hash=h"}),
                )
            return
        if "vk.com/video_ext.php" in url:
            route.fulfill(status=200, content_type="text/html", body="<html><body>VK Player</body></html>")
            return
        if "cdn.test/clip.mp4" in url:
            route.fulfill(status=200, content_type="video/mp4", body=b"")
            return
        if "partial=1" in url:
            route.fulfill(status=200, content_type="text/html", body=full_partial)
            return
        route.fulfill(status=200, content_type="text/html", body=host_html)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page(viewport={"width": 1280, "height": 850})
        page.route("**/*", route_handler)
        page.goto("http://p22t64.test/web/tasks", wait_until="domcontentloaded")

        page.locator("#opener").click()
        modal = page.locator("[data-task-results-modal]")
        expect(modal).to_have_attribute("open", "")

        # Open raw posts drawer: only first 10 rendered initially
        drawer = modal.locator("[data-raw-posts-drawer]")
        drawer.locator("summary.task-result-raw-summary").click()
        expect(drawer).to_have_attribute("open", "")
        expect(drawer.locator("[data-evidence-item]")).to_have_count(10)
        more_btn = drawer.locator("[data-posts-more]")
        expect(more_btn).to_have_text("Показать ещё (15)")

        # Click "Показать ещё (15)" fallback -> loads page 2 (posts 11..20)
        more_btn.click()
        expect(drawer.locator("[data-evidence-item]")).to_have_count(20)
        expect(more_btn).to_have_text("Показать ещё (5)")

        # Scroll modal body to bottom -> IntersectionObserver loads page 3 (posts 21..25) and removes pager
        modal_body = modal.locator("[data-task-results-modal-body]")
        modal_body.evaluate("(el) => { el.scrollTop = el.scrollHeight; }")
        expect(drawer.locator("[data-evidence-item]")).to_have_count(25)
        expect(drawer.locator("[data-posts-pager]")).to_have_count(0)

        # Dynamically loaded post #15 keeps continuing numbering and text toggle
        post15 = drawer.locator("[data-evidence-item='5_15']")
        expect(post15.locator(".task-result-post-author")).to_contain_text("15")
        post15.locator("[data-post-toggle]").click()
        expect(post15.locator("[data-post-full]")).to_be_visible()

        # Open unified slider from post #1 first photo
        modal_body.evaluate("(el) => { el.scrollTop = 0; }")
        post1 = drawer.locator("[data-evidence-item='5_1']")
        post1.locator('[data-lightbox-type="image"]').first.click()

        lightbox = page.locator("[data-results-lightbox]")
        expect(lightbox).to_have_attribute("open", "")
        expect(lightbox.locator("[data-lightbox-counter]")).to_have_text("1 из 4")
        expect(lightbox.locator("[data-lightbox-thumb-idx]")).to_have_count(4)
        expect(lightbox.locator("[data-lightbox-img]")).to_be_visible()

        # Swipe left on viewport -> slide 2 (second photo)
        vp = lightbox.locator("[data-lightbox-viewport]")
        box = vp.bounding_box()
        assert box is not None
        cx = box["x"] + box["width"] / 2
        cy = box["y"] + box["height"] / 2
        page.mouse.move(cx + 80, cy)
        page.mouse.down()
        page.mouse.move(cx - 80, cy, steps=5)
        page.mouse.up()
        expect(lightbox.locator("[data-lightbox-counter]")).to_have_text("2 из 4")

        # Next -> slide 3 (VK video resolved via endpoint into iframe)
        lightbox.locator("[data-lightbox-next]").click()
        expect(lightbox.locator("[data-lightbox-counter]")).to_have_text("3 из 4")
        iframe = lightbox.locator("iframe.results-lightbox-iframe")
        expect(iframe).to_be_visible()
        expect(iframe).to_have_attribute("src", "https://vk.com/video_ext.php?oid=-1&id=99&hash=h")
        assert len(video_calls) == 1

        # Next -> slide 4 (direct video unmounts iframe and mounts <video>)
        lightbox.locator("[data-lightbox-next]").click()
        expect(lightbox.locator("[data-lightbox-counter]")).to_have_text("4 из 4")
        expect(lightbox.locator("iframe.results-lightbox-iframe")).to_have_count(0)
        video_el = lightbox.locator("video.results-lightbox-video")
        expect(video_el).to_be_visible()
        expect(video_el).to_have_attribute("src", "https://cdn.test/clip.mp4")

        # Escape closes slider and clears active video
        page.keyboard.press("Escape")
        expect(lightbox).not_to_have_attribute("open", "")
        expect(lightbox.locator("video.results-lightbox-video")).to_have_count(0)

        # Unavailable VK video fallback check (in a fresh page/cache state: click another video tile after clearing cache via reload)
        video_unavailable["flag"] = True
        page.reload(wait_until="domcontentloaded")
        page.locator("#opener").click()
        expect(modal).to_have_attribute("open", "")
        drawer.locator("summary.task-result-raw-summary").click()
        drawer.locator('[data-evidence-item="5_1"] [data-lightbox-type="video"]').first.click()
        expect(lightbox).to_have_attribute("open", "")
        expect(lightbox.locator(".results-lightbox-fallback")).to_be_visible()
        expect(lightbox.locator(".results-lightbox-fallback-link")).to_have_attribute(
            "href", "https://vk.com/video-1_99"
        )
        expect(lightbox.locator(".results-lightbox-fallback-link")).to_have_text("Открыть в VK ↗")

        browser.close()
