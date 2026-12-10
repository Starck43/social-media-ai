"""Chromium browser tests for P22-T62: lazy VK engagement disclosures and editor scenario sync."""

from __future__ import annotations

__source_only__ = True

import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]


def _templates() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(ROOT / "app" / "web" / "templates")),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["ui_label"] = lambda value: value
    env.filters["urlencode"] = lambda value: quote(str(value), safe="")
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    env.globals["static_v"] = lambda path: f"/static/{path}"
    env.globals["url_for"] = lambda _name, path="": f"/static/{path}"
    env.globals["csrf_token"] = lambda request=None: "test-csrf"
    return env


def _results_fixtures():
    env = _templates()
    post = dict(
        id=1,
        source_id=2939,
        external_id="19149862_2382",
        title="Публикация VK",
        text="Текст публикации",
        metrics={"reactions": 80, "comments": 1},
        reaction_people=[],
        saved_comments=[],
        can_lazy_reactions=True,
        can_lazy_comments=True,
    )
    conclusion = dict(
        id=1,
        display_title="Вывод",
        analysis_summary="Сводка",
        content_statistics={},
        sentiment={"score": None},
        coverage={"incomplete": False},
        raw_posts=[post],
        raw_posts_count=1,
    )
    content = env.get_template("web/_task_results_content.html").render(
        task=dict(id=2, title="Задача", href="/web/tasks/2", can_edit=False),
        mode="analysis",
        conclusions=[conclusion],
        digests=[],
        unanalyzed_items=[],
        run_count=1,
    )
    css = "\n".join((ROOT / "app/static/css" / f).read_text() for f in ("theme.css", "ui.css", "task-results.css"))
    modal = env.get_template("web/_task_results_modal.html").render()
    js = (ROOT / "app/static/js/task-results-modal.js").read_text()
    drawer_host_html = (
        f'<!doctype html><html><head><meta charset="utf-8"><style>{css}</style></head>'
        f'<body class="ui-shell"><a href="/web/tasks/2/results" data-task-results-open="/web/tasks/2/results" id="opener">Результаты</a>'
        f"{modal}<script>{js}</script></body></html>"
    )
    standalone_html = (
        f'<!doctype html><html><head><meta charset="utf-8"><style>{css}</style></head>'
        f'<body class="ui-shell"><div class="task-results-standalone">{content}</div>'
        f"<script>{js}</script></body></html>"
    )
    return drawer_host_html, standalone_html, content


def test_lazy_engagement_loads_once_and_retries_after_error_in_drawer_and_standalone():
    drawer_host_html, standalone_html, partial_content = _results_fixtures()
    reaction_requests = []
    comment_attempts = {"count": 0}

    def handle_route(route):
        url = route.request.url
        if "/results/engagement" in url and "kind=reactions" in url:
            reaction_requests.append(url)
            route.fulfill(
                status=200,
                content_type="text/html",
                body='<ul><li><a href="https://vk.com/id1">Елена Лайк ↗</a> · Нравится</li></ul><p>Показаны загруженные из VK участники.</p>',
            )
            return
        if "/results/engagement" in url and "kind=comments" in url:
            comment_attempts["count"] += 1
            if comment_attempts["count"] == 1:
                route.fulfill(status=500, content_type="text/html", body="error")
                return
            route.fulfill(
                status=200,
                content_type="text/html",
                body="<ul><li><strong>Олег</strong><p>Живой комментарий</p></li></ul><p>Показаны загруженные из VK комментарии.</p>",
            )
            return
        if "partial=1" in url:
            route.fulfill(status=200, content_type="text/html", body=partial_content)
            return
        if "/standalone" in url:
            route.fulfill(status=200, content_type="text/html", body=standalone_html)
            return
        route.fulfill(status=200, content_type="text/html", body=drawer_host_html)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page(viewport={"width": 1280, "height": 850})
        page.route("http://results.test/**", handle_route)

        # 1. Drawer mode: lazy load reactions (cached on re-open) & comments (retry after 500)
        page.goto("http://results.test/web/tasks")
        page.locator("#opener").click()
        page.locator("[data-raw-posts-drawer] > summary").click()

        reactions_summary = page.get_by_text("Реакции: 80", exact=True)
        reactions_summary.click()
        expect(page.get_by_text("Елена Лайк ↗", exact=True)).to_be_visible()
        assert len(reaction_requests) == 1
        # Close and re-open must NOT re-fetch
        reactions_summary.click()
        reactions_summary.click()
        assert len(reaction_requests) == 1

        comments_summary = page.get_by_text("Комментарии: 1", exact=True)
        comments_summary.click()
        retry_btn = page.locator("[data-lazy-engagement-retry]")
        expect(retry_btn).to_be_visible()
        retry_btn.click()
        expect(page.get_by_text("Живой комментарий", exact=True)).to_be_visible()
        assert comment_attempts["count"] == 2

        # 2. Standalone /web/tasks/2/results page mode
        reaction_requests.clear()
        page.goto("http://results.test/web/tasks/2/results/standalone")
        page.locator("[data-raw-posts-drawer] > summary").click()
        page.get_by_text("Реакции: 80", exact=True).click()
        expect(page.get_by_text("Елена Лайк ↗", exact=True)).to_be_visible()
        assert len(reaction_requests) == 1
        browser.close()


def test_task_editor_updates_collection_checkboxes_on_scenario_change():
    env = _templates()
    html_part = env.get_template("web/_task_editor_automation.html").render(
        values={"task_type": "social", "scenario_id": ""},
        task_type="social",
        human_fields=False,
        editing_task=SimpleNamespace(id=2, version=4),
        selected_sources=set(),
        timezone_name="Europe/Moscow",
        automation={
            "platforms": {"vk": "ВКонтакте"},
            "source_types": {},
            "sources": [],
            "scenarios": [(10, "Активность"), (7, "Только комментарии")],
            "scenario_defaults": {
                "10": {"comments": True, "likes": True, "reposts": True},
                "7": {"comments": True, "likes": False, "reposts": False},
            },
            "can_digest": True,
            "can_create_scenario": False,
        },
    )
    js = (ROOT / "app/static/js/task-editor.js").read_text()
    page_html = (
        f'<!doctype html><html><head><meta charset="utf-8"></head><body>'
        f'<form data-task-editor data-task-id="2">'
        f"<div data-task-step-controls hidden></div><div data-task-summary hidden></div>"
        f'<div data-task-step="main"><input name="title" value="t"></div>'
        f"{html_part}</form><script>{js}</script></body></html>"
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page()
        page.set_content(page_html)
        comments_cb = page.locator('input[name="collection_content_types"][value="comments"]')
        likes_cb = page.locator('input[name="collection_engagement_types"][value="likes"]')
        reposts_cb = page.locator('input[name="collection_engagement_types"][value="reposts"]')
        assert not comments_cb.is_checked()
        assert not likes_cb.is_checked()
        assert not reposts_cb.is_checked()

        page.evaluate(
            """(val) => {
                const inp = document.querySelector('input[name="scenario_id"]');
                inp.value = val;
                inp.dispatchEvent(new Event("input", { bubbles: true }));
            }""",
            "10",
        )
        assert comments_cb.is_checked()
        assert likes_cb.is_checked()
        assert reposts_cb.is_checked()

        page.evaluate(
            """(val) => {
                const inp = document.querySelector('input[name="scenario_id"]');
                inp.value = val;
                inp.dispatchEvent(new Event("input", { bubbles: true }));
            }""",
            "7",
        )
        assert comments_cb.is_checked()
        assert not likes_cb.is_checked()
        assert not reposts_cb.is_checked()
        browser.close()


def test_task_card_results_tab_reuses_partial_and_lazy_engagement():
    _, _, partial_content = _results_fixtures()
    css = "\n".join((ROOT / "app/static/css" / f).read_text() for f in ("theme.css", "ui.css", "task-results.css"))
    dialog_js = (ROOT / "app/static/js/task-editor-dialog.js").read_text()
    results_js = (ROOT / "app/static/js/task-results-modal.js").read_text()
    card_html = (
        f'<!doctype html><html><head><meta charset="utf-8"><style>{css}</style></head>'
        f'<body class="ui-shell">'
        f"<div data-task-drawer-root>"
        f'<div role="tablist">'
        f'<button type="button" role="tab" data-hub-tab-btn="manage" aria-selected="true">Управление</button>'
        f'<button type="button" role="tab" data-hub-tab-btn="results" aria-selected="false">Результаты</button>'
        f"</div>"
        f'<div data-hub-tab-pane="manage"><p>Панель управления</p></div>'
        f'<div data-hub-tab-pane="results" hidden><div class="task-results-embedded" data-task-results-panel="/web/tasks/2/results"></div></div>'
        f"</div>"
        f"<script>{dialog_js}\n{results_js}</script></body></html>"
    )

    partial_fetches = []
    engagement_fetches = []

    def handle_route(route):
        url = route.request.url
        if "/results/engagement" in url:
            engagement_fetches.append(url)
            route.fulfill(
                status=200,
                content_type="text/html",
                body='<ul><li><a href="https://vk.com/id1">Елена Лайк ↗</a></li></ul>',
            )
            return
        if "partial=1" in url:
            partial_fetches.append(url)
            route.fulfill(status=200, content_type="text/html", body=partial_content)
            return
        route.fulfill(status=200, content_type="text/html", body=card_html)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page(viewport={"width": 1280, "height": 850})
        page.route("http://results.test/**", handle_route)
        page.goto("http://results.test/web/tasks/2")
        assert len(partial_fetches) == 0

        page.locator('[data-hub-tab-btn="results"]').click()
        expect(page.get_by_text("Вывод", exact=True)).to_be_visible()
        assert len(partial_fetches) == 1

        # Switching away and back does not re-fetch already-loaded partial
        page.locator('[data-hub-tab-btn="manage"]').click()
        page.locator('[data-hub-tab-btn="results"]').click()
        assert len(partial_fetches) == 1

        # Lazy reactions inside the embedded tab work via the shared loader
        page.locator("[data-raw-posts-drawer] > summary").click()
        page.get_by_text("Реакции: 80", exact=True).click()
        expect(page.get_by_text("Елена Лайк ↗", exact=True)).to_be_visible()
        assert len(engagement_fetches) == 1
        browser.close()
