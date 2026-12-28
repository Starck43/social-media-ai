"""Settings navigation and tariff presentation against synthetic, offline data."""

import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, context, environment, offline

__source_only__ = True

TABS = ("account", "tariff", "models", "connections", "notifications", "workspace", "team")
RESET = datetime(2027, 1, 1, tzinfo=timezone.utc)


def settings_context(tab, *, manager=True, yandex=True):
    ctx = context("owner-workspace" if manager else "member-workspace")
    ctx.update(
        tab=tab,
        visible_tabs=TABS,
        account_limits_enabled=True,
        account_limits={
            "enabled": True,
            "plan_status": "active",
            "plan": {
                "name": "Профессиональный",
                "days": 30,
                "used": "54",
                "reserved": "12",
                "remaining": "14",
                "limit": "80",
                "maximum": 80000,
                "progress": 66000,
                "until": "15.01.2027 12:00",
                "models": [("Model B · ×2", "54")],
                "search": {"used": 20, "reserved": 5, "limit": 150, "reset_at": RESET},
            },
            "personal": [("Model A", "1 520")],
            "budget": {"used": "1,20", "limit": "5", "reserved": "0,20", "complete": False},
        },
        workspace_plan="free",
        workspace_budget=3.0,
        plan_usage={"max_sources": "2/3"},
        maintenance_controls=[
            dict(name="hourly-learn", id=2, revoke=False, limit="5", confirmation="synthetic-signature")
        ],
        yandex_usage={"used": 4, "limit": 10, "reset_at": RESET, "price": None, "unit": "request"} if yandex else None,
    )
    return ctx


def render_page(tab, **options):
    return environment().get_template("web/settings.html").render(**settings_context(tab, **options))


def test_settings_have_one_grouped_navigation_and_an_independent_profile():
    page = BeautifulSoup(render_page("account"), "html.parser")
    groups = page.select(".settings-nav [role=group]")
    assert [group["aria-label"] for group in groups] == ["Личные", "Пространство"]
    assert [a["href"] for a in page.select(".settings-nav a")] == [f"/web/settings?tab={tab}" for tab in TABS]
    assert page.select_one('.settings-nav a[aria-current="page"]')["href"].endswith("tab=account")
    assert page.select_one(".settings-body section h3").get_text(strip=True) == "Профиль"
    assert page.select_one('dialog form[action="/web/settings/account/password"]')
    assert page.select_one('form[action="/web/logout"]')
    assert page.select_one('form[action="/web/settings/account/delete"][data-confirm-email]')
    assert not page.select("#account-tariff, #maintenance-payers, #yandex-usage, [data-notification-editor]")


def test_tariff_separates_meters_and_workspace_rights():
    page = BeautifulSoup(render_page("tariff"), "html.parser")
    assert page.select_one(".ui-credit-balance progress")["value"] == "66000"
    assert page.select_one("#publication-search-usage progress")["value"] == "25"
    assert page.select_one("#yandex-usage progress")["value"] == "4"
    assert "Цена не установлена" in page.select_one("#yandex-usage").get_text()
    assert "15.01.2027 12:00 UTC" in page.select_one(".ui-credit-balance").get_text()
    assert "В резерве 5" in page.select_one("#publication-search-usage").get_text()
    assert "Model A" not in page.select_one("#account-tariff").get_text()
    assert "Model A" in page.select_one("#personal-keys-title").parent.parent.get_text()
    assert page.select_one("#maintenance-payers form[data-confirm] button[disabled]")
    assert page.select_one("dialog#settings-plans table")
    assert "2/3" in page.select_one("#workspace-limits").get_text()
    assert not page.select('form[action="/web/settings/plan"], form[action="/web/settings/account/password"]')

    member = BeautifulSoup(render_page("tariff", manager=False), "html.parser")
    assert member.select_one("#yandex-usage")
    assert not member.select("#settings-plans, [data-dialog-open=settings-plans]")
    assert "2/3" not in member.select_one("#workspace-limits").get_text()
    denied = BeautifulSoup(render_page("tariff", manager=False, yandex=False), "html.parser")
    assert not denied.select("#workspace-limits, #yandex-usage")
    assert "Поиск Яндекса" not in denied.get_text()
    ctx = settings_context("tariff")
    ctx["yandex_usage"]["used"] = None
    unknown = BeautifulSoup(environment().get_template("web/settings.html").render(**ctx), "html.parser")
    assert "нет данных" in unknown.select_one("#yandex-usage").get_text()
    assert not unknown.select("#yandex-usage progress")


def test_only_workspace_managers_receive_delivery_controls():
    workspace = BeautifulSoup(render_page("workspace"), "html.parser")
    assert workspace.select_one('#settings-digest-targets form[action="/web/settings/channels/12"]')
    assert workspace.select_one("form[data-result-retention-form]")
    assert not workspace.select("#settings-plans, #maintenance-payers, #account-tariff")
    member = BeautifulSoup(render_page("workspace", manager=False), "html.parser")
    assert member.select_one("[data-workspace-readonly]")
    assert not member.select(".settings-body form, #settings-digest-targets")
    assert "ID чата" not in member.get_text()


@pytest.mark.parametrize(("width", "mode"), [(360, "dark"), (820, "light"), (1440, "light"), (1280, "dark")])
def test_settings_keyboard_dialogs_and_old_bookmarks(width, mode):
    vendor = Path(os.environ.get("SETTINGS_TEST_VENDOR_DIR", "/nonexistent"))
    pages = {tab: offline(render_page(tab)) for tab in ("account", "tariff", "workspace", "notifications")}
    base = "http://fixture.test/web/settings"
    posts, summary_calls = [], []

    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "fixture.test":
            return route.abort()
        if url.path.startswith("/static/vendor/"):
            asset = vendor / Path(url.path).name
            if asset.is_file():
                return route.fulfill(path=asset)
            return route.fulfill(content_type="application/javascript", body="window.tailwind ||= {};")
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        if url.path == "/web/settings":
            return route.fulfill(content_type="text/html", body=pages[parse_qs(url.query)["tab"][0]])
        if url.path == "/web/settings/account/limits":
            summary_calls.append(url.path)
        if req.method == "POST":
            posts.append(url.path)
        return route.fulfill(json={})

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": width, "height": 840})
        page.set_default_timeout(3500)
        page.route("**/*", intercept)
        page.goto(base + "?tab=account")
        page.evaluate("mode => window.AppTheme.setMode(mode)", mode)
        menu = page.locator(".settings-menu-trigger")
        if width < 1024:
            menu.press("Enter")
            expect(page.locator(".settings-nav a")).to_have_count(7)
            page.locator(".settings-nav a").first.press("Escape")
            expect(menu).to_be_focused()
            expect(page.locator(".settings-nav")).to_be_hidden()
        password = page.locator("#account-password")
        password.press("Enter")
        current = page.locator('#password-dialog input[name="current_password"]')
        expect(current).to_be_focused()
        current.fill("synthetic")
        page.keyboard.press("Escape")
        expect(password).to_be_focused()
        expect(current).to_have_value("")
        page.goto(base + "?tab=account#account-password")
        expect(current).to_be_focused()
        page.keyboard.press("Escape")
        expect(password).to_be_focused()
        page.goto(base + "?tab=account#account-tariff")
        page.wait_for_url(urljoin(base, "?tab=tariff#account-tariff"))
        expect(page.locator("#account-tariff")).to_be_visible()
        button = page.locator('[data-dialog-open="settings-plans"]')
        button.press("Enter")
        expect(page.locator("#settings-plans table")).to_be_visible()
        column = page.locator("#settings-plans th[scope=col]").last
        mobile_label = page.locator("#settings-plans .settings-plan-label").last
        expect(mobile_label if width < 661 else column).to_be_visible()
        assert page.locator("#settings-plans").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        page.keyboard.press("Escape")
        expect(button).to_be_focused()
        page.goto(base + "?tab=account#maintenance-payers")
        page.wait_for_url(urljoin(base, "?tab=tariff#maintenance-payers"))
        payer = page.locator("#maintenance-payers button")
        payer.press("Enter")
        expect(page.locator("#ui-confirm")).to_be_visible()
        page.keyboard.press("Escape")
        expect(payer).to_be_focused()
        page.goto(base + "?tab=account#account-notifications")
        page.wait_for_url(urljoin(base, "?tab=notifications#account-notifications"))
        expect(page.locator("#account-notifications")).to_be_visible()
        page.goto(base + "?tab=workspace#settings-digest-targets")
        expect(page.locator("#settings-digest-targets")).to_be_visible()
        assert page.locator(".settings-page").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert not posts and not summary_calls
        browser.close()
