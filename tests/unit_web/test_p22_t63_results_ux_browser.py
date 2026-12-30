"""Unit and Chromium browser tests for P22-T63 results UX, per-item delete, pagination, and video poster."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape
from playwright.sync_api import expect, sync_playwright

__source_only__ = True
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


def _build_results_html(*, empty_after_delete: bool = False):
    env = _templates()
    reactions = [{"name": f"Участник {i}", "label": "Нравится", "url": f"https://vk.com/id{i}"} for i in range(1, 26)]
    comments = [
        {
            "author_name": f"Автор {i}",
            "text": f"Комментарий номер {i}",
            "permalink": f"https://vk.com/wall1_1?reply={i}",
        }
        for i in range(1, 26)
    ]
    post = {
        "id": 101,
        "source_id": 5,
        "external_id": "101_1",
        "author_name": "Анна Стрижова",
        "permalink": "https://vk.com/wall1_1",
        "published_at": "05.12.2026 19:09",
        "text": "Короткий текст поста",
        "metrics": {"reactions": 25, "comments": 25, "views": 11},
        "reaction_people": reactions,
        "saved_comments": comments,
        "can_lazy_reactions": False,
        "can_lazy_comments": False,
        "attachments": [
            {
                "type": "video",
                "poster": "https://sun9-1.userapi.com/video-poster.jpg",
                "page": "https://vk.com/video-1_99",
                "status": "page_reference",
                "label": "Видео",
            }
        ],
    }
    conclusion = {
        "id": 77,
        "display_title": "Вывод по материалам",
        "analysis_summary": "Краткая сводка",
        "content_statistics": {"total_posts": 1, "total_reactions": 25},
        "sentiment": {"score": 0.95},
        "coverage": {"incomplete": False, "reasons": []},
        "analyzed_at": "сегодня, 00:38",
        "platform_label": "VK",
        "source_name": "Анна Стрижова",
        "analytics_url": "/web/analytics/77",
        "raw_posts": [] if empty_after_delete else [post],
        "raw_posts_count": 0 if empty_after_delete else 1,
    }
    content = env.get_template("web/_task_results_content.html").render(
        task={"id": 2, "title": "Тестовая задача", "href": "/web/tasks/2", "can_edit": True},
        mode="analysis",
        mode_label="Анализ по сценарию",
        conclusions=[] if empty_after_delete else [conclusion],
        digests=[],
        collected_items=[],
        unanalyzed_items=[],
        run_count=1,
        can_delete_analysis=True,
        can_delete_collected=True,
        can_delete_results=True,
        csrf="test-csrf",
    )
    css = "\n".join((ROOT / "app/static/css" / f).read_text() for f in ("theme.css", "ui.css", "task-results.css"))
    modal = env.get_template("web/_task_results_modal.html").render()
    confirm_modal = env.get_template("web/_confirm.html").render()
    js = (
        (ROOT / "app/static/js/ui-confirm.js").read_text()
        + "\n"
        + (ROOT / "app/static/js/task-results-modal.js").read_text()
    )
    drawer_host = (
        f'<!doctype html><html><head><meta charset="utf-8"><style>{css}</style></head>'
        f'<body class="ui-shell"><a id="opener" href="/web/tasks/2/results" data-task-results-open="/web/tasks/2/results">Результаты</a>'
        f"{modal}{confirm_modal}<script>{js}</script></body></html>"
    )
    embedded_host = (
        f'<!doctype html><html><head><meta charset="utf-8"><style>{css}</style></head>'
        f'<body class="ui-shell"><div class="task-results-embedded" data-task-results-panel="/web/tasks/2/results">{content}</div>'
        f"{confirm_modal}<script>{js}</script></body></html>"
    )
    return drawer_host, embedded_host, content


def test_video_poster_omits_watch_video_link_and_renders_fallback_without_poster():
    env = _templates()
    with_poster = env.get_template("web/_post_evidence_list.html").render(
        posts=[
            {
                "id": 1,
                "metrics": {},
                "attachments": [{"type": "video", "poster": "https://img/p.jpg", "page": "https://vk.com/v1"}],
            }
        ]
    )
    assert 'href="https://vk.com/v1"' in with_poster
    assert "Смотреть видео" not in with_poster

    without_poster = env.get_template("web/_post_evidence_list.html").render(
        posts=[
            {
                "id": 2,
                "metrics": {},
                "attachments": [{"type": "video", "page": "https://vk.com/v2"}],
            }
        ]
    )
    assert 'href="https://vk.com/v2"' in without_poster
    assert "Открыть видео ↗" in without_poster


def test_engagement_pagination_renders_10_per_page():
    env = _templates()
    items = [{"name": f"User {i}", "label": "Нравится"} for i in range(1, 24)]
    html = env.get_template("web/_post_engagement_body.html").render(kind="reactions", items=items, source="saved")
    assert html.count("data-engagement-item") == 23
    assert html.count(" hidden>") == 13
    assert "Показать ещё (13)" in html
    assert '<a href="#" class="task-result-engagement-more"' in html
    assert "ui-control task-result-engagement-more" not in html


@pytest.mark.parametrize("width", [390, 1280])
def test_expanded_engagement_layout_pagination_and_per_item_delete_in_chromium(width):
    drawer_host, embedded_host, initial_partial = _build_results_html()
    _, _, post_deleted_partial = _build_results_html(empty_after_delete=True)
    posts_made = []

    def route_handler(route):
        req = route.request
        if req.method == "POST" and req.url.endswith("/web/tasks/2/results/delete"):
            posts_made.append(req.post_data)
            route.fulfill(
                status=200, content_type="application/json", body='{"removed":1,"deleted":1,"retained_shared":0}'
            )
            return
        if "partial=1" in req.url:
            body = post_deleted_partial if posts_made else initial_partial
            route.fulfill(status=200, content_type="text/html", body=body)
            return
        if "/embedded" in req.url:
            route.fulfill(status=200, content_type="text/html", body=embedded_host)
            return
        route.fulfill(status=200, content_type="text/html", body=drawer_host)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.route("http://ux.test/**", route_handler)

        # 1. Drawer modal: open raw drawer, expand reactions, check layout & pagination
        page.goto("http://ux.test/web/tasks")
        page.locator("#opener").click()
        drawer = page.locator("[data-task-results-modal]")
        expect(drawer).to_have_attribute("open", "")
        expect(
            drawer.locator("[data-result-conclusion='77'] .task-result-conclusion-actions button", has_text="Удалить")
        ).to_be_visible()
        expect(drawer.locator("a", has_text="Смотреть видео")).to_have_count(0)

        drawer.locator(".task-result-raw-summary").click()
        reactions_details = drawer.locator("details.task-result-engagement").nth(0)
        reactions_details.locator("summary").click()
        expect(reactions_details).to_have_attribute("open", "")

        # Initially 10 visible reactions + "Показать ещё (15)"
        expect(reactions_details.locator("[data-engagement-item]:visible")).to_have_count(10)
        more_btn = reactions_details.locator("[data-engagement-more]")
        expect(more_btn).to_have_text("Показать ещё (15)")
        more_btn.click()
        expect(reactions_details.locator("[data-engagement-item]:visible")).to_have_count(20)
        expect(more_btn).to_have_text("Показать ещё (5)")
        more_btn.click()
        expect(reactions_details.locator("[data-engagement-item]:visible")).to_have_count(25)
        expect(more_btn).to_have_count(0)

        # Layout verification: author stays at top of post header, body has 2px left border, no horizontal overflow
        layout = page.evaluate(
            """() => {
            const modalBody = document.querySelector('[data-task-results-modal-body]');
            const post = document.querySelector('.task-result-post');
            const author = post.querySelector('.task-result-post-author');
            const body = post.querySelector('details.task-result-engagement .task-result-engagement-body');
            const postRect = post.getBoundingClientRect();
            const authorRect = author.getBoundingClientRect();
            const bodyRect = body.getBoundingClientRect();
            return {
                overflow: modalBody.scrollWidth > modalBody.clientWidth + 1,
                authorTopOffset: authorRect.top - postRect.top,
                bodyBelowAuthor: bodyRect.top >= authorRect.bottom - 2,
                bodyFullWidthRatio: bodyRect.width / postRect.width,
                borderLeft: getComputedStyle(body).borderLeftWidth,
            };
        }"""
        )
        assert not layout["overflow"], layout
        assert layout["authorTopOffset"] < 40, layout
        assert layout["bodyBelowAuthor"], layout
        assert layout["bodyFullWidthRatio"] > 0.85, layout
        assert layout["borderLeft"] == "2px", layout

        # Per-post delete button sits after views; cancelling #ui-confirm sends no POST, accepting submits item_id=101
        post_delete_btn = drawer.locator(".task-result-post-metrics [data-task-results-item-delete] button")
        expect(post_delete_btn).to_be_visible()
        post_delete_btn.click()
        confirm_dialog = page.locator("#ui-confirm")
        expect(confirm_dialog).to_have_attribute("open", "")
        confirm_dialog.locator("[data-confirm-cancel]").click()
        assert len(posts_made) == 0
        post_delete_btn.click()
        expect(confirm_dialog).to_have_attribute("open", "")
        confirm_dialog.locator("[data-confirm-accept]").click()
        expect(drawer.locator("[data-result-conclusion]")).to_have_count(0)
        assert len(posts_made) == 1
        assert 'name="kind"' in posts_made[0] and "collected" in posts_made[0]
        assert 'name="item_id"' in posts_made[0] and "101" in posts_made[0]

        # 2. Embedded Results tab: per-analysis delete button refreshes embedded panel cleanly
        posts_made.clear()
        page.goto("http://ux.test/web/tasks/2/embedded")
        panel = page.locator("[data-task-results-panel]")
        ana_delete_btn = panel.locator(
            "[data-result-conclusion='77'] .task-result-conclusion-actions [data-task-results-item-delete] button"
        )
        expect(ana_delete_btn).to_be_visible()
        ana_delete_btn.click()
        expect(page.locator("#ui-confirm")).to_have_attribute("open", "")
        page.locator("#ui-confirm [data-confirm-accept]").click()
        expect(panel.locator("[data-result-conclusion]")).to_have_count(0)
        assert len(posts_made) == 1
        assert 'name="kind"' in posts_made[0] and "analysis" in posts_made[0]
        assert 'name="item_id"' in posts_made[0] and "77" in posts_made[0]

        browser.close()
