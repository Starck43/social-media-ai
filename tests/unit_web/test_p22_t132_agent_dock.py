"""T132: real shared shell/JS with a synthetic authorized page projection; no DB or provider."""

from __future__ import annotations

import os
from urllib.parse import urlsplit

import pytest

from tests.shared.settings_layout_fixtures import ROOT, context, environment
from tests.shared.template_shell import shell_perms

__source_only__ = True

PAGE = """{% extends "web/base.html" %}
{% block content %}
<button type="button" data-evidence-trigger data-evidence-context-type="analytics"
 data-evidence-context-id="9" data-evidence-title="Нерелевантная строка">Открыть строку</button>
{% if user and tenant and perms and perms.can_open_chat %}
<a href="/web/chat" data-ask-agent-trigger>Перейти в чат</a>
<script type="application/json" data-dock-context-data>{{ projection|tojson }}</script>
{% endif %}
{% endblock %}"""
QUESTION = "Какой следующий шаг у задачи #37?"


def _html(section="dashboard", boundary="cloud", **overrides):
    ctx = context("member-workspace")
    ctx.update(overrides)
    ctx.update(
        section=section,
        projection={
            "title": "Сегодня",
            "context_type": "page",
            "context_id": "today",
            "boundary": boundary,
            "suggestions": [{"label": "Разобрать задачу #37", "prompt": QUESTION}],
        },
    )
    return environment().from_string(PAGE).render(**ctx)


@pytest.mark.parametrize(
    "patch",
    [
        {"perms": shell_perms()},
        {"perms": None},
        {"tenant": None},
        {"user": None},
        {"request": {"query_params": {"embedded": "1"}}},
        {"section": "chat"},
    ],
)
def test_shell_has_no_duplicate_or_unauthorized_dock(patch):
    rendered = _html(**patch)
    assert "data-chat-dock-toggle" not in rendered
    assert 'id="chat-dock-drawer"' not in rendered


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN") or None)
        yield browser
        browser.close()


def _load(page, html):
    requests = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc == "fixture.test":
            if url.path == "/":
                return route.fulfill(content_type="text/html; charset=utf-8", body=html)
            if url.path.startswith("/static/"):
                asset = ROOT / "app" / url.path.lstrip("/")
                if asset.is_file():
                    return route.fulfill(path=str(asset))
            if url.path == "/web/chat" and route.request.method == "POST":
                requests.append(route.request.post_data or "")
                return route.fulfill(json={"messages": [{"role": "assistant", "content": "Ответ стенда"}]})
        # External CDNs, real accounts, provider calls and other application requests are not used.
        return route.abort()

    page.route("**/*", serve)
    page.goto("http://fixture.test/", wait_until="load")
    return requests


@pytest.mark.parametrize("width,touch", [(1440, False), (390, True)])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_today_dock_prefills_preserves_draft_and_only_explicit_send_posts(browser, width, touch, theme):
    from playwright.sync_api import expect

    context = browser.new_context(
        viewport={"width": width, "height": 844 if touch else 900},
        is_mobile=touch,
        has_touch=touch,
        color_scheme=theme,
        reduced_motion="reduce",
    )
    try:
        page = context.new_page()
        sent = _load(page, _html())
        assert page.evaluate("window.AppTheme.isDark") is (theme == "dark")
        toggle = page.locator("[data-chat-dock-toggle]")
        expect(toggle).to_have_count(1)
        expect(toggle).to_have_accessible_name("Спросить агента")
        box = toggle.bounding_box()
        assert box is not None and 44 <= box["width"] <= 46 and box["height"] >= 44
        if touch:
            toggle.tap()
        else:
            toggle.hover()
            expect(toggle.locator(".chat-dock-toggle-label")).to_have_css("opacity", "1")
            assert toggle.bounding_box()["width"] > box["width"] + 40
            page.mouse.move(0, 0)
            page.keyboard.press("Tab")
            toggle.focus()
            expect(toggle.locator(".chat-dock-toggle-label")).to_have_css("opacity", "1")
            toggle.press("Enter")
        expect(toggle).to_have_attribute("aria-expanded", "true")
        assert page.evaluate("document.body.style.overflow") == "hidden"
        expect(page.locator("[data-dock-open-full]")).to_have_attribute("href", "/web/chat")
        assert page.locator("[data-dock-input-id]").input_value() == ""
        assert page.locator("[data-dock-input-type]").input_value() == ""
        field = page.locator("[data-dock-input]")
        field.fill("Мой черновик")
        question = page.get_by_role("button", name="Разобрать задачу #37")
        seen = []
        page.on("request", lambda req: seen.append(req.url))
        question.click()
        question.click()
        expect(field).to_have_value("Мой черновик\n" + QUESTION)
        expect(field).to_be_focused()
        assert seen == [] and sent == []
        expect(page.locator("[data-dock-placeholder]")).to_be_visible()
        page.keyboard.press("Escape")
        expect(toggle).to_be_focused()
        expect(toggle).to_have_attribute("aria-expanded", "false")
        assert page.evaluate("document.body.style.overflow") == ""
        launcher = page.get_by_role("link", name="Перейти в чат")
        launcher.click()
        expect(field).to_have_value("Мой черновик\n" + QUESTION)
        assert sent == []
        page.get_by_role("button", name="Отправить в чат").click()
        expect(page.get_by_text("Ответ стенда", exact=True)).to_be_visible()
        assert len(sent) == 1 and QUESTION in sent[0] and 'name="context_id"' not in sent[0]
        page.keyboard.press("Escape")
        expect(launcher).to_be_focused()
    finally:
        context.close()


def test_today_restricted_boundary_blocks_prefill_and_submission(browser):
    from playwright.sync_api import expect

    page = browser.new_page()
    try:
        sent = _load(page, _html(boundary="local_only"))
        page.locator("[data-chat-dock-toggle]").click()
        expect(page.locator("[data-dock-local-only-refusal]")).to_be_visible()
        expect(page.get_by_role("button", name="Разобрать задачу #37")).to_be_disabled()
        expect(page.locator("[data-dock-send]")).to_be_disabled()
        assert sent == [] and page.locator("[data-dock-input]").input_value() == ""
    finally:
        page.close()


def test_non_dashboard_keeps_intentional_entity_quick_reply(browser):
    from playwright.sync_api import expect

    page = browser.new_page()
    try:
        sent = _load(page, _html(section="analytics"))
        page.locator("[data-chat-dock-toggle]").click()
        assert page.locator("[data-dock-input-id]").input_value() == "9"
        page.get_by_role("button", name="Разобрать задачу #37").click()
        expect(page.get_by_text("Ответ стенда", exact=True)).to_be_visible()
        assert len(sent) == 1 and QUESTION in sent[0] and 'name="context_id"' in sent[0]
    finally:
        page.close()
