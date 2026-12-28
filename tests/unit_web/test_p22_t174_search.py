"""Quiet settings, safe per-window search controls, and real browser interactions."""

import os
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

from tests.unit_web.test_p22_t135_task_context import render
from tests.unit_web.test_p22_t165_search_pauses import dashboard

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2] / "app"


def card(*, editor=True):
    preview = dict(
        owner=editor,
        edit=editor,
        can_configure=editor,
        eligible=True,
        options={"daily": 250, "requests": 9, "scanned": 100, "automatic": True},
        limits=dict(scanned=100, saved=80, inputs=30, comments=20, requests=9),
        waiting=False,
        review=False,
        stopped=False,
        remaining=235,
        revision=3,
        parent=22,
    )
    return render(
        editor=editor,
        task_overrides={
            "plan_values": {"task_type": "social", "platforms": ["vk"], "queries": "пример"},
            "can_edit_plan": editor,
            "search_preview": preview,
        },
    )


def test_task_card_quiet_by_default():
    doc = BeautifulSoup(card(), "html.parser")
    assert "Одна порция поиска" not in doc.get_text()
    assert "Проверить до" not in doc.get_text()
    settings = doc.select_one("[data-type-sidebar] details#task-search-options:not([open])")
    assert settings and settings.select_one("details:not([open]) [name=requests]")
    assert not settings.find_parent("form") and not settings.select("form form")
    assert "тариф" not in settings.get_text().lower()
    assert not BeautifulSoup(card(editor=False), "html.parser").select("[data-search-settings]")


@pytest.mark.asyncio
@pytest.mark.parametrize("scanned,requests", [(1000, 20), (2000, 10)])
async def test_page_estimate_is_limited_to_current_portion(monkeypatch, scanned, requests):
    from cryptography.fernet import Fernet

    from app.core.config import settings
    from app.services import task_search_batches as batches

    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    row = NS(cursor_encrypted=batches._encode({"seen": []}))
    batch = batches.Batch(row, {"limits": dict(scanned=scanned, requests=requests, saved=1000)})
    feed = {}
    for page in range(5):
        batch.take("requests", 1)
        batch.take("scanned", 100)
        await batch.record_page(
            feed=feed,
            offset=page * 100,
            size=100,
            total=12400 if page < 4 else 12500,
            returned=100,
            cursor="private-token",
        )
        if page == 3:
            assert batch.pages == dict(estimate=12400, processed=4, expected=10, capacity=1000, overflow=True)
    assert batch.pages == {"processed": 5}


def run_view(*, status="more", count=4, total=10, allowed=True, legacy=False, hard=None):
    from app.services.task_search_summary import summary

    snap = dict(
        scheduled=False,
        counts=dict(scanned=40, saved=33, requests=4, comments=0),
        analyzed=0,
        start="2026-12-25T12:00:00+00:00",
        target="2026-12-26T12:00:00+00:00",
        budget={},
        hard_limit=hard,
    )
    if not legacy:
        snap.update(window=dict(scanned=100, saved=87), pages={"processed": count, "expected": total})
    view = summary(NS(snapshot=snap, status=status, task_id=135, run_id=22, parent_id=19, revision=3))
    if allowed and status in {"more", "unknown"}:
        view.update(workspace=7, actor=101, can_continue=not hard, skip=True, edit="edit=1#task-queries")
    return view


def fragments(view):
    env = Environment(loader=FileSystemLoader(ROOT / "web/templates"), autoescape=True)
    env.filters.update(human_dt=lambda value, **kwargs: str(value))
    phase = dict(key="collection", label="Сбор", state="done", total=2, processed=1, percent=50)
    receipt = dict(
        run_id=22,
        task_id=135,
        status="done",
        status_label="Выполнено частично",
        search=view,
        live=False,
        phases=[phase],
        effective_at="26.12.2026 12:00",
    )
    return (
        env.get_template("web/_task_run_history.html").render(receipts=[receipt], csrf="fixture"),
        env.get_template("web/_task_run_live.html").render(receipt=receipt, outcome={}, csrf="fixture"),
    )


def test_history_and_modal_share_safe_progress():
    for html in fragments(run_view()):
        doc = BeautifulSoup(html, "html.parser")
        pages = doc.select_one(".task-search-pages")
        assert (
            pages["aria-valuenow"] == "4" and pages["aria-valuemax"] == "10" and "примерно" in pages["aria-valuetext"]
        )
        assert len(pages.select("span")) == 10 and len(pages.select(".is-processed")) == 4
        assert doc.select_one('[data-phase="collection"] [aria-valuenow="50"]')
        assert "Получено 40" in html and "Сохранено уникальных 33" in html and "Сохранено уникальных 87" in html
        assert doc.select_one("form[data-confirm] [name=command][value=skip]")
        assert doc.select_one('[data-search-continue] [name=parent][value="22"]')
        assert doc.select_one('a[href="/web/tasks/135?edit=1#task-queries"]')
    for html in fragments(run_view(total=123456, allowed=False)):
        doc = BeautifulSoup(html, "html.parser")
        assert len(doc.select(".task-search-pages span")) == 24
        assert not doc.select("[data-search-summary] form, [data-search-summary] a")
    for html in fragments(run_view(total=None)):
        assert "Общее число неизвестно" in html and 'class="task-search-pages"' not in html
    for html in fragments(run_view(legacy=True)):
        assert "Страниц VK" not in html and "За период" not in html
    for html in fragments(run_view(status="skipped", hard="vk_cursor")):
        assert "Остаток периода пропущен" in html and "Сузьте" not in html
    for status in ("review", "stopped", "failure", "skipped"):
        for html in fragments(run_view(status=status)):
            assert not BeautifulSoup(html, "html.parser").select("[data-search-summary] form")
            if status == "review":
                assert "Повтор заблокирован" in html and "Как обратиться в поддержку" in html
                assert "задаче №135, запуск №22" in html and "Получено 40" not in html


@pytest.mark.parametrize("width,theme", [(360, "dark"), (1280, "light"), (360, "light"), (1280, "dark")])
def test_browser_settings_and_partial(width, theme):
    posted = []
    history, live = fragments(run_view())
    doc = card()

    def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if url.netloc != "task.test":
            return route.abort()
        if url.path.startswith("/static/") and url.path.endswith((".js", ".css")):
            file = ROOT / url.path.lstrip("/")
            return route.fulfill(path=file) if file.is_file() else route.abort()
        if request.method == "POST" and url.path == "/web/tasks/135/search-batch":
            posted.append(request.post_data)
            return route.fulfill(json={"ok": True})
        if url.path == "/web/tasks/135":
            return route.fulfill(content_type="text/html", body=doc)
        if url.path == "/web/":
            return route.fulfill(content_type="text/html", body=dashboard())
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": width, "height": 800}, color_scheme=theme)
        page.set_default_timeout(3000)
        page.route("**/*", serve)
        page.goto("https://task.test/web/tasks/135?edit=1")
        expect(page.locator("[name=daily]")).not_to_be_visible()
        page.locator("[data-type-toggle]").click()
        block = page.locator("#task-search-options")
        expect(block).to_be_visible()
        expect(block.locator("[name=daily]")).not_to_be_visible()
        block.locator("summary").first.focus()
        page.keyboard.press("Enter")
        expect(block.locator("[name=daily]")).to_have_value("250")
        expect(block.locator("[name=automatic]")).to_be_checked()
        expect(block.locator("[name=requests]")).not_to_be_visible()
        page.locator("#task-queries").fill("несохранённое изменение")
        block.locator("[name=daily]").fill("350")
        block.get_by_role("button", name="Сохранить лимиты").click()
        expect(block.get_by_role("status")).to_contain_text("Лимиты сохранены")
        assert len(posted) == 1 and "350" in posted[0] and "несохранённое изменение" not in posted[0]
        expect(page.locator("#task-queries")).to_have_value("несохранённое изменение")
        assert block.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        page.locator("[data-type-close]").click()
        page.locator('[data-hub-tab-btn="manage"]').click()
        page.locator("[data-task-run-history]").evaluate("(el,html) => el.innerHTML=html", history)
        summary = page.locator("[data-search-summary]")
        expect(summary.get_by_role("button", name="Продолжить")).to_be_visible()
        assert summary.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        page.locator("[data-task-run-modal-body]").evaluate("(el,html) => el.innerHTML=html", live)
        page.locator("[data-task-run-modal]").evaluate("el => el.showModal()")
        modal = page.locator("[data-task-run-modal]")
        expect(modal.locator(".task-search-pages span")).to_have_count(10)
        assert modal.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        modal.get_by_role("button", name="Пропустить остаток периода").click()
        expect(page.locator("#ui-confirm")).to_be_visible()
        page.locator("#ui-confirm [data-confirm-cancel]").first.click()
        assert len(posted) == 1
        page.goto("https://task.test/web/")
        notice = dict(
            task_id=135,
            run_id=22,
            revision=3,
            title="Ищем документы",
            limit=True,
            progress="Сохранено 33",
            can_continue=True,
            can_skip=True,
        )
        page.evaluate(
            """items => renderSearchPauses(items,{'X-App-Workspace':'7','X-App-User':'101'},'fixture')""",
            [notice, notice],
        )
        banner = page.locator("main [data-search-pauses]")
        expect(banner.locator("a")).to_have_count(1)
        expect(banner.locator("a")).to_have_attribute("href", "/web/tasks/135?tab=manage#run-22")
        expect(banner.locator('form [name=parent][value="22"]')).to_have_count(2)
        expect(banner.locator("form[data-confirm] [value=skip]")).to_have_count(1)
        page.evaluate(
            """item => renderSearchPauses([item],{'X-App-Workspace':'7','X-App-User':'101'},'fixture')""",
            notice,
        )
        expect(banner.locator("a")).to_contain_text("Ищем документы")
        assert banner.locator("[data-search-limit-links] > div").evaluate(
            "el => [...el.children].map(child => child.tagName)"
        ) == ["A", "P", "FORM", "FORM"]
        page.evaluate("item => renderSearchPauses([item])", dict(notice, can_skip=False, can_continue=False))
        expect(banner.locator("form")).to_have_count(0)
        page.evaluate("() => renderSearchPauses([])")
        expect(banner).to_be_hidden()
        expect(banner.locator("form")).to_have_count(0)
        browser.close()
