"""Offline bell/toast browser contract; supply the shell's pinned Alpine JS locally."""

from os import environ
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("width,height,theme", [(1440, 900, "light"), (390, 844, "dark"), (844, 390, "dark")])
def test_bell_toast_and_persisted_inbox(width, height, theme):
    alpine = Path(environ.get("T149_ALPINE_JS") or "/nonexistent/alpine.js")
    if not alpine.is_file():
        pytest.skip("Set T149_ALPINE_JS to local Alpine 3.14.1 (same version as base.html)")
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    bell = env.get_template("web/_shell_notifications.html").render(
        csrf="fixture",
        tenant=SimpleNamespace(id=7),
        user=SimpleNamespace(id=101),
        task_outcome_toast_ms=4000,
        static_v=lambda path: "/static/" + path,
    )
    styles = "\n".join(
        (ROOT / "app/static/css" / file).read_text()
        for file in ("theme.css", "ui.css", "shell.css", "work-redesign.css")
    )
    layout = (
        f'<!doctype html><html data-theme="{theme}" class="{theme}"><head>'
        '<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
        f"<style>{styles}</style>"
        '<script defer src="/shell.js"></script><script defer src="/alpine.js"></script></head>'
        f'<body class="ui-shell" data-shell-section="today">{bell}<nav class="work-mobile-nav"></nav></body></html>'
    )
    context = {"workspace_id": 7, "user_id": 101}
    preferences = dict(
        version=2,
        tasks=True,
        popup=True,
        quiet=False,
        start="22:00",
        end="08:00",
        categories=dict(
            results="popup",
            errors="popup",
            connections="off",
            reminders="off",
            approvals="off",
            digests="off",
            delivery="off",
            limits="off",
        ),
    )

    def item(identity, title, status):
        return dict(
            key=f"notification:user:101:{identity}",
            kind="notification",
            scope="personal",
            user_id=101,
            workspace_id=7,
            id=identity,
            read_id=identity,
            title=title,
            message="",
            created_at="2026-12-25T00:00:00Z",
            toast_status=status,
            action="read",
            destination=f"/notifications/open/{identity}",
            category="errors" if status == "error" else "results",
        )

    items = [item(1, "Старый итог", "success")]

    def serve(route):
        path = route.request.url
        if path.endswith("/alpine.js"):
            return route.fulfill(path=alpine)
        if path.endswith("/shell.js"):
            return route.fulfill(path=ROOT / "app/static/js/shell.js")
        if path.endswith("/web/notifications/preferences"):
            return route.fulfill(json={"user_id": 101, "preferences": preferences})
        if path.endswith("/web/notifications"):
            return route.fulfill(
                json=dict(
                    context=context,
                    notifications=items,
                    count=len(items),
                    complete=True,
                    has_more=False,
                    task_events_authorized=True,
                )
            )
        return route.fulfill(content_type="text/html", body=layout)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium")
        page = browser.new_page(
            viewport=dict(width=width, height=height),
            has_touch=width < 1024,
            is_mobile=width < 1024,
            device_scale_factor=1,
            color_scheme=theme,
        )
        page.route("http://bell.test/**", serve)
        page.goto("http://bell.test/")
        button = page.get_by_role("button", name="Уведомления", exact=True)
        badge = page.locator("#bell-count")
        toast = page.locator(".shell-task-toast")
        expect(badge).to_have_text("1")
        expect(toast).to_have_count(0)
        items.insert(0, item(2, "Задача: синтетический сбой", "error"))
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(toast).to_be_visible()
        expect(toast).to_contain_text("Ошибка")
        expect(toast).to_contain_text("Задача: синтетический сбой")
        rect = toast.bounding_box()
        viewport = page.evaluate("({width: innerWidth, height: innerHeight})")
        assert rect["x"] >= 0 and rect["x"] + rect["width"] <= viewport["width"]
        assert rect["y"] >= 0 and rect["y"] + rect["height"] <= viewport["height"]
        expect(toast).to_have_count(0, timeout=6000)
        expect(badge).to_have_text("2")
        button.click()
        panel = page.get_by_role("dialog", name="Уведомления")
        expect(panel.get_by_text("Старый итог")).to_be_visible()
        expect(panel.get_by_text("Задача: синтетический сбой")).to_be_visible()
        page.keyboard.press("Escape")
        expect(panel).to_be_hidden()
        expect(button).to_be_focused()
        browser.close()
