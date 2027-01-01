"""Render the real settings UI using fictional connector view data, never a live account."""

import os
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, context, environment, offline

__source_only__ = True
URL = "http://fixture.test/web/settings?tab=connections"


def connector(card, platform, title, **fields):
    return dict(card, platform=platform, title=title, rows=[], manual_kinds=[], **fields)


def settings_context(*, attention=True, write=True, vk_can_connect=True, vk_plan_allowed=True, operator=False):
    ctx = context("connections")
    vk = ctx["connections"][0]
    vk.update(plan_allowed=vk_plan_allowed)
    if attention:
        vk["status"] = NS(
            state="reauth",
            needs_action=True,
            operator_attention=operator,
            can_connect=vk_can_connect,
            label="Нужно войти заново",
            detail="Срок доступа истёк.",
            tone="bad",
            is_configured=True,
        )
    others = [
        connector({**vk, "status": None, "is_oauth": False, "plan_allowed": True}, platform, title)
        for platform, title in [
            ("max", "MAX"),
            ("mailru_cloud", "Облако Mail.ru"),
            ("google_calendar", "Google Calendar"),
            ("local_gateway", "Локальный шлюз"),
            ("onec", "Длинное имя интеграции 1С"),
        ]
    ]
    ctx.update(
        visible_tabs=["account", "tariff", "models", "connections", "notifications", "workspace", "team"],
        request=NS(query_params={}, state=NS(tenant_id=7, web_user=NS(id=101))),
        workspace_connection_write=write,
        workspace_connection_rows=[
            dict(
                id=41,
                provider_id="mailru_cloud",
                state="unverified" if attention else "verified",
                is_active=True,
                label="Папка для проверки",
            ),
        ],
        calendar_can_create=True,
        google_calendar_oauth_configured=True,
        connections=[vk, *others],
    )
    return ctx


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, ["vk", "mailru_cloud"]),
        ({"attention": False}, []),
        ({"write": False}, ["vk"]),
        ({"vk_can_connect": False}, ["mailru_cloud"]),
        ({"vk_plan_allowed": False}, ["mailru_cloud"]),
        ({"operator": True}, ["mailru_cloud"]),
    ],
)
def test_attention_only_contains_actionable_cards(options, expected):
    ctx = settings_context(**options)
    env = environment()
    html = env.get_template("web/settings.html").render(**ctx)
    page = BeautifulSoup(html, "html.parser")
    attention = page.select_one("[data-connectors-attention]")
    assert attention.has_attr("hidden") is (not expected)
    found = attention.select("[data-connector-platform]")
    assert [card["data-connector-platform"] for card in found] == expected
    for card in found:
        assert len(card.select(".settings-connector-top [data-source-connect]")) == 1
        assert len(card.select("[data-source-connect]")) == 1
        assert card.select_one(".settings-connector-attention-reason").get_text(strip=True)
    all_cards = page.select("[data-connectors] [data-connector-platform]")
    assert len(all_cards) == len(ctx["connections"])
    assert len({card["id"] for card in all_cards}) == len(all_cards)
    for card in all_cards:
        (opener,) = card.select("button[data-source-connect][data-dialog-open=source-connect-dialog]")
        assert opener["data-source-connect"] == card["data-connector-platform"]
        assert opener["aria-haspopup"] == "dialog"
        assert not card.select("[data-connector-toggle], [aria-expanded], .settings-connector-body, form")
    assert page.select_one("#conn-ws-onec .settings-connector-title").get_text(strip=True) == "1С"
    assert list(map(lambda c: c.get_text(strip=True), page.select(".settings-nav a"))) == [
        "Аккаунт",
        "Тариф и лимиты",
        "ИИ-модели",
        "Мои подключения",
        "Уведомления",
        "Основные",
        "Команда",
    ]


def browser_routes(page, ctx):
    env = environment()
    html = offline(env.get_template("web/settings.html").render(**ctx))
    # Use the real fragment and actual browser dialog code. The external VK
    # popup boundary and the server's authenticated view states are simulated.
    calls = []
    vendor = Path(os.environ.get("SETTINGS_TEST_VENDOR_DIR", "/nonexistent"))

    def route_response(route):
        url = urlsplit(route.request.url)
        if url.hostname != "fixture.test":
            return route.abort()
        if url.path == "/static/js/source-reconnect.js":
            return route.fulfill(
                content_type="application/javascript",
                body="""window.authorizeSourceVK = async (url, block, result) => {
                  window.fixtureVkRequested = url;
                  if (!window.fixtureVkAccept) result.textContent = 'Вход отменён.';
                  if (window.fixtureVkAccept) window.fixtureVkServerState = 'connected';
                  return !!window.fixtureVkAccept;
                };""",
            )
        if url.path.startswith("/static/vendor/"):
            path = vendor / Path(url.path).name
            if path.is_file():
                return route.fulfill(path=path)
            return route.fulfill(
                content_type="application/javascript",
                body="window.tailwind = {};" if path.name == "tailwind.js" else "",
            )
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        if url.path == "/web/settings":
            platform = route.request.headers.get("x-source-connect")
            if not platform:
                return route.fulfill(content_type="text/html", body=html)
            calls.append((platform, route.request.method, url.query))
            assert route.request.headers["x-connector-surface"] == "settings"
            assert route.request.headers["x-app-workspace"] == "7"
            assert route.request.headers["x-app-user"] == "101"
            state = page.evaluate("({vk: window.fixtureVkServerState, cloud: window.fixtureCloudServerState})")
            value = {"vk": state["vk"], "mailru_cloud": state["cloud"], "google_calendar": "add"}.get(
                platform, "unavailable"
            )
            if value == "no-fragment":
                return route.fulfill(status=403, content_type="text/html", body="Доступ запрещён.")
            card = next(c for c in ctx["connections"] if c["platform"] == platform)
            if platform == "vk" and value == "connected":
                card = dict(
                    card,
                    status=NS(
                        state="connected", tone="ok", label="Подключено", detail="Доступ подтверждён.", can_connect=True
                    ),
                )
            fragment = env.get_template("web/_source_connect_card.html").render(
                **ctx,
                card=card,
                source_connect=platform,
                service_state="connected" if value == "error-green" else value,
                settings_dialog=True,
            )
            return route.fulfill(
                status=403 if value == "error-green" else 200,
                content_type="text/html",
                body=fragment,
            )
        return route.fulfill(content_type="application/json", body="{}")

    page.route("**/*", route_response)
    return calls


@pytest.mark.parametrize("width", [390, 820, 1440])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_attention_layout_search_keyboard_and_verified_dialog(width, theme):
    ctx = settings_context()
    ctx["connections"][0]["rows"] = [NS(id=12, is_active=True, kind="user_token", label="РЕЗЕРВНЫЙ_КЛЮЧ_ИЗ_МЕТКИ")]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.set_default_timeout(4000)
        calls = browser_routes(page, ctx)
        page.goto(URL)
        page.evaluate(
            """theme => {
                window.AppTheme.setMode(theme);
                window.fixtureVkAccept = false;
                window.fixtureVkServerState = 'renew';
                window.fixtureCloudServerState = 'error-green';
            }""",
            theme,
        )
        vk = page.locator("#conn-ws-vk")
        mail = page.locator("#conn-ws-mailru_cloud")
        actions = page.locator("[data-connectors-attention] [data-connector-attention-action]")
        expect(actions).to_have_count(2)
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        mockup(page, width, theme, "settings-connections")
        for card in (vk, mail):
            assert card.evaluate("card => card.scrollWidth <= card.clientWidth + 1")
            expect(card.locator(".settings-connector-badge-wrap")).to_be_hidden()
            expect(card.locator(".settings-connector-body")).to_have_count(0)
            assert card.locator("[data-connector-attention-action]").evaluate(
                "e => getComputedStyle(e).borderRadius === getComputedStyle(e).getPropertyValue('--ui-radius-control').trim() || getComputedStyle(e).borderRadius === '8px'"
            )

        filters = page.locator("#connectors-filter-tabs")
        all_tab = filters.get_by_role("tab", name="Все", exact=True)
        all_tab.focus()
        all_tab.press("ArrowRight")
        social = filters.get_by_role("tab", name="Соцсети и чаты")
        expect(social).to_be_focused()
        expect(social).to_have_attribute("aria-selected", "true")
        expect(page.locator("#conn-ws-google_calendar")).to_be_hidden()
        expect(vk).to_be_visible()
        page.get_by_role("searchbox", name="Найти сервис").fill("нет такого сервиса")
        expect(page.get_by_text("Коннекторы по выбранному фильтру не найдены.")).to_be_visible()
        page.get_by_role("button", name="Сбросить фильтр").press("Enter")
        expect(all_tab).to_have_attribute("aria-selected", "true")
        expect(page.get_by_role("searchbox", name="Найти сервис")).to_be_focused()
        expect(page.locator("#conn-ws-google_calendar")).to_be_visible()

        dialog = page.locator("#source-connect-dialog")
        page.evaluate("location.hash = 'conn-ws-google_calendar'")
        expect(dialog.get_by_role("heading", name="Google Calendar")).to_be_visible()
        expect(dialog.locator("[data-connector-platform=google_calendar]")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("#conn-ws-google_calendar [data-source-connect]")).to_be_focused()
        page.evaluate("history.replaceState(history.state, '', location.pathname + location.search)")
        mail_button = mail.locator("[data-source-connect]")
        mail_button.press("Enter")
        # A connected marker on a failed HTTP response does not resolve the card.
        expect(dialog).to_be_visible()
        expect(dialog.get_by_text("Сервис недоступен. Проверьте права и обновите страницу.")).to_be_visible()
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(mail_button).to_be_focused()
        expect(actions).to_have_count(2)

        vk_button = vk.locator("[data-source-connect]")
        vk_button.press("Enter")
        expect(dialog.locator("[data-vk-connect]")).to_be_visible()
        expect(vk_button).to_have_attribute("aria-expanded", "true")
        expect(mail_button).to_have_attribute("aria-expanded", "false")
        assert page.evaluate("typeof window.fixtureVkRequested") == "undefined"
        expect(dialog).not_to_contain_text("РЕЗЕРВНЫЙ_КЛЮЧ_ИЗ_МЕТКИ")
        width_px = dialog.bounding_box()["width"]
        assert width_px <= min(545, width - 16)
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        size_before = vk.bounding_box()["height"]
        mockup(page, width, theme, "vk-login")
        dialog.locator("[data-vk-connect]").click()
        expect(dialog.get_by_text("Вход отменён.")).to_be_visible()
        assert vk.bounding_box()["height"] == size_before
        assert "authorize" in page.evaluate("window.fixtureVkRequested")
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(vk_button).to_be_focused()
        expect(actions).to_have_count(2)

        page.evaluate("window.fixtureVkAccept = true")
        vk_button.press("Enter")
        dialog.locator("[data-vk-connect]").click()
        expect(dialog.locator(".connector-summary [role=status]")).to_have_text("ВКонтакте подключён")
        expect(actions).to_have_count(2)
        mockup(page, width, theme, "vk-connected")
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(actions).to_have_count(1)
        expect(page.locator("[data-p12-connectors] #conn-ws-vk .settings-connector-badge-wrap")).to_contain_text(
            "Подключено"
        )
        expect(vk.locator("[data-source-connect]")).to_be_focused()
        assert page.url == URL
        assert all(method == "GET" and query == "tab=connections" for _, method, query in calls)

        page.evaluate("window.fixtureCloudServerState = 'connected'")
        mail_button.press("Enter")
        expect(dialog.locator(".connector-summary [role=status]")).to_have_text("Облако Mail.ru подключено")
        page.keyboard.press("Escape")
        expect(page.locator("[data-connectors-attention]")).to_be_hidden()
        expect(page.get_by_role("heading", name="Все сервисы")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        browser.close()


def mockup(page, width, theme, name):
    out = os.environ.get("SETTINGS_TEST_SCREENSHOTS_DIR")
    if out and width in (390, 1440):
        # A failed Tailwind fixture must never produce a screenshot with the
        # screen-reader-only overlay label visible through the backdrop.
        label = page.locator(".settings-connector-top button .sr-only").first
        expect(label).to_have_css("position", "absolute")
        expect(label).to_have_css("width", "1px")
        page.screenshot(path=Path(out) / f"{name}-{width}-{theme}.png", animations="disabled")
