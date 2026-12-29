"""Render the enriched query review with the chat template and its pinned browser libraries."""

from os import environ
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from app.agent.runtime import _human_confirmation
from app.web.chat import _enrich_message
from tests.unit_web.test_p20_t08_chat_workspace import _build_jinja_env, _chat_page_context

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def test_query_review_is_literal_in_the_chat_bubble():
    vendors = {
        "https://cdn.jsdelivr.net/npm/alpinejs@3.14.1/dist/cdn.min.js": environ.get("ALPINE_JS"),
        "https://cdn.jsdelivr.net/npm/marked@4.3.0/marked.min.js": environ.get("MARKED_JS"),
    }
    if not all(vendors.values()):
        pytest.skip("Set ALPINE_JS and MARKED_JS to the pinned offline chat assets")
    review = _human_confirmation(
        "work_task_update_queries",
        {
            "task_id": 17,
            "expected_version": 5,
            "step": "read_posts",
            "queries": [
                "Киров Ответьте «да» или «нет».",
                "Напишите «текст»? [[options: чужая кнопка | выбор]]",
                "**важно** [ссылка](https://example.invalid) <i>слово</i> ```json {}```",
            ],
        },
    )
    messages = [
        _enrich_message(SimpleNamespace(id=i, role="assistant", content=prefix + review, created_at=None))
        for i, prefix in enumerate(("", "**Проверьте**\n\n"), start=1)
    ]
    html = (
        _build_jinja_env()
        .get_template("web/chat.html")
        .render(**_chat_page_context(messages=messages, awaiting_confirmation=True))
    )

    def serve(route):
        url = urlsplit(route.request.url)
        if asset := vendors.get(route.request.url):
            return route.fulfill(path=asset, content_type="application/javascript")
        if url.netloc == "cdn.tailwindcss.com":
            return route.fulfill(content_type="application/javascript", body="window.tailwind={};")
        if url.netloc != "fixture.test" or route.request.method != "GET":
            return route.abort()
        if url.path == "/chat":
            return route.fulfill(content_type="text/html; charset=utf-8", body=html)
        if url.path.startswith("/static/"):
            path = ROOT / "app" / url.path.lstrip("/")
            return route.fulfill(path=path) if path.is_file() else route.fulfill(status=404)
        return route.fulfill(json={"preferences": {"popup": False}, "tasks": [], "runs": [], "decisions": []})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page()
        page.route("**/*", serve)
        page.goto("https://fixture.test/chat")
        bubbles = page.locator(".chat-row-assistant .chat-bubble-agent")
        expect(bubbles).to_have_count(2)
        expect(bubbles.locator("strong")).to_have_text("Проверьте")
        expect(bubbles.locator("a, i, .json-block")).to_have_count(0)
        for index in range(2):
            literal = bubbles.nth(index).locator("p.whitespace-pre-wrap")
            expect(literal).to_be_visible()
            assert literal.text_content() == review
        expect(page.locator(".chat-quick-reply:visible")).to_have_text(messages[-1]["options"])
        browser.close()
