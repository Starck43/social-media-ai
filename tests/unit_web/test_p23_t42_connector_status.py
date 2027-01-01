"""Settings catalog + real VK state transitions. No DB, credential or provider calls."""

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from app.integrations.catalog import WORKSPACE_PROVIDERS
from app.services.social import connections
from app.web.settings_connector_cards import expand_mail_cards
from tests.shared.settings_layout_fixtures import environment
from tests.unit_web.test_connection_settings_attention import URL, browser_routes, mockup, settings_context

__source_only__ = True


def test_all_verified_badges_match_and_unknown_accounts_never_turn_green():
    ctx = settings_context(attention=False, write=False)
    vk, *others = ctx["connections"]
    vk["status"] = connections.ConnectionStatus("vk", "connected", "VK ID", "", False)
    others[-1]["tile_state"] = "connected"
    for provider in ("yandex_calendar", "yandex_disk", "slack"):
        others.append(dict(others[0], platform=provider, title=provider))
    rows = [
        dict(provider_id=key, state="verified", is_active=True)
        for key in (
            "max",
            "yandex_disk",
            "mailru_cloud",
            "google_calendar",
            "yandex_calendar",
            "mailru_mail",
            "yandex_mail",
            "yandex_mail",
            "custom_mail",
            "gmail",
        )
    ]
    mail = dict(others[0], platform="email", provider_forms=WORKSPACE_PROVIDERS)
    cards = expand_mail_cards([vk, *others, mail], rows, False)
    gmail = next(c for c in cards if c.get("card_key") == "gmail")
    gmail.update(gmail_oauth_offer=True, gmail_oauth_state="verified", gmail_oauth_account="test@example.test")
    ctx.update(
        connections=cards,
        workspace_connection_rows=rows,
        slack_connections=[dict(is_active=True, usable_state="connected")],
        slack_transport_enabled=True,
    )
    template = environment().get_template("web/settings.html")
    doc = BeautifulSoup(template.render(**ctx), "html.parser")
    pills = doc.select("[data-connectors] .settings-connector-card--active .settings-connector-pill--ok")
    assert len(pills) == 12
    assert {p.get_text(strip=True) for p in pills} == {"Подключено"}
    assert "test@example.test" not in doc.get_text()

    # A saved IMAP login cannot prove Google access. A disabled row cannot
    # downgrade the active disk, nor may one good grant conceal a failed one.
    gmail.update(gmail_oauth_state="reauth")
    ctx["slack_transport_enabled"] = False
    rows.extend(
        [
            dict(provider_id="max", state="unverified", is_active=True),
            dict(provider_id="google_calendar", state="reauth", is_active=True),
            dict(provider_id="yandex_calendar", state="unverified", is_active=True),
            dict(provider_id="yandex_disk", state="unverified", is_active=False),
        ]
    )
    doc = BeautifulSoup(template.render(**ctx), "html.parser")
    for key in ("max", "google_calendar", "yandex_calendar", "gmail", "slack"):
        assert not doc.select(
            f"#conn-ws-{key}.settings-connector-card--active, #conn-ws-{key} .settings-connector-pill--ok"
        )
    assert doc.select_one("#conn-ws-yandex_disk .settings-connector-pill--ok")
    assert (
        doc.select_one("#conn-ws-google_calendar .settings-connector-pill").get_text(strip=True)
        == "Нужен повторный вход"
    )


def test_same_empty_and_operator_states_across_social_mail_and_other_cards():
    ctx = settings_context(attention=False)
    vk = ctx["connections"][0]
    raw = dict(vk, platform="email", status=None, provider_forms=WORKSPACE_PROVIDERS)
    ctx["connections"] = expand_mail_cards([*ctx["connections"], raw], [], True)
    ctx["workspace_connection_rows"] = []
    template = environment().get_template("web/settings.html")
    for configured, expected in ((True, "Не подключено"), (False, "Не настроено")):
        for card in ctx["connections"]:
            card["show_unconfigured"] = not configured
        doc = BeautifulSoup(template.render(**ctx), "html.parser")
        for key in ("vk", "max", "gmail", "mailru_mail", "custom_mail", "yandex_mail", "google_calendar", "onec"):
            tile = doc.select_one(f"#conn-ws-{key}")
            assert tile.select_one(".settings-connector-pill--idle").get_text(strip=True) == expected
            assert bool(tile.select_one("[data-source-connect]")) is configured


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("meta", "step", "label"),
    [
        ({"refresh_available": True}, "saved", "Ожидает продления"),
        ({"refresh_available": False}, "renew", "Нужен повторный вход"),
        (
            {"refresh_available": True, "refresh_failed_at": datetime.now(timezone.utc).isoformat()},
            "renew",
            "Нужен повторный вход",
        ),
        ({"refresh_available": True, "refresh_attempt": {"state": "unreadable"}}, "unavailable", "Нужен администратор"),
    ],
)
async def test_expired_vk_metadata_never_requests_unnecessary_sign_in(monkeypatch, meta, step, label):
    row = NS(meta=meta, expires_at=datetime.now(timezone.utc) - timedelta(minutes=5))
    vault = AsyncMock(return_value=row)
    monkeypatch.setattr(connections, "_vault_row", vault)
    ctx = settings_context(attention=False)
    card = ctx["connections"][0]
    card["status"] = await connections.connection_status("vk", 101)
    vault.assert_awaited_once_with(101, "vk", "user_token")
    env = environment()
    tile = BeautifulSoup(env.get_template("web/settings.html").render(**ctx), "html.parser").select_one("#conn-ws-vk")
    assert tile.select_one(".settings-connector-pill").get_text(strip=True) == label
    assert "settings-connector-card--active" not in tile["class"]
    assert tile.has_attr("data-connector-attention") == (step == "renew")
    html = env.get_template("web/_source_connect_card.html").render(
        **ctx, card=card, source_connect="vk", settings_dialog=True, service_state=step
    )
    doc = BeautifulSoup(html, "html.parser")
    assert bool(doc.find(attrs={"data-vk-connect": True})) == (step == "renew")
    if step == "renew":
        assert doc.select_one("[data-vk-connect]").get_text(strip=True) == "Обновить подключение"
    elif step == "unavailable":
        assert "Обратитесь к администратору" in doc.get_text()
    else:
        assert "автоматически" in doc.get_text()


@pytest.mark.parametrize("mode", ["legacy", "manual", "no_message_view", "read_only"])
def test_unavailable_grants_keep_their_independent_revocation(mode):
    ctx = settings_context(attention=False, write=mode != "read_only")
    card = ctx["connections"][0]
    card.update(
        is_oauth=mode != "legacy",
        rows=[NS(id=27, kind="user_token", is_active=True), NS(id=28, kind="oauth_pending", is_active=True)],
        status=connections.ConnectionStatus("vk", "connected", "VK", "", False, manual_token=mode == "manual"),
    )
    ctx["perms"].can = lambda model, action: mode != "no_message_view" or (model, action) != ("comms.message", "view")
    ctx.update(vk_history_workspace=7, vk_history_active=True)
    env = environment()
    if mode == "manual":
        tile = BeautifulSoup(env.get_template("web/settings.html").render(**ctx), "html.parser").select_one(
            "#conn-ws-vk"
        )
        assert tile.select_one(".settings-connector-pill--warn").get_text(strip=True) == "Доступ не проверен"
        assert "settings-connector-card--active" not in tile["class"]
    html = env.get_template("web/_source_connect_card.html").render(
        **ctx,
        card=card,
        source_connect="vk",
        settings_dialog=True,
        service_state="saved" if mode == "manual" else "connected",
    )
    doc = BeautifulSoup(html, "html.parser")
    paths = [form["action"] for form in doc.select("form")]
    assert paths == [
        "/settings/vk-history/disable",
        "/web/settings/credentials/27/disable" if mode == "legacy" else "/connections/vk/disconnect",
    ]
    assert all(form["method"] == "post" and form["data-confirm"] for form in doc.select("form"))


@pytest.mark.parametrize(("width", "theme"), [(390, "dark"), (1440, "light")])
def test_reopening_vk_projects_verified_access_or_new_reauth_without_login(width, theme):
    ctx = settings_context(attention=False)
    vk = ctx["connections"][0]
    vk.update(
        status=connections.ConnectionStatus("vk", "renewal_unverified", "Продление не проверено", "", False),
        rows=[NS(id=27, kind="user_token", is_active=True)],
    )
    ctx.update(vk_history_workspace=7, vk_history_active=False)
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 880})
        page.set_default_timeout(5000)
        calls = browser_routes(page, ctx)
        page.goto(URL)
        page.evaluate("theme => window.AppTheme.setMode(theme)", theme)
        tile = page.locator("#conn-ws-vk")
        opener = tile.locator("[data-source-connect]")
        dialog = page.locator("#source-connect-dialog")
        expect(tile.locator(".settings-connector-pill--warn")).to_have_text("Ожидает продления")
        for state in ("saved", "connected", "renew"):
            if state == "renew":
                vk["status"] = connections.ConnectionStatus("vk", "reauth", "Нужен вход", "Срок истёк.", True)
            page.evaluate("state => window.fixtureVkServerState = state", state)
            opener.press("Enter")
            expect(dialog.locator(f'[data-service-state="{state}"]')).to_be_visible()
            expect(dialog.get_by_role("button", name="Отключить", exact=True)).to_be_visible()
            expect(dialog.locator('[action*="/credentials/"]')).to_have_count(0)
            if state == "renew":
                expect(dialog.locator("[data-vk-connect]")).to_have_text("Обновить подключение")
                expect(dialog.locator('[action="/settings/vk-history/enable"]')).to_have_count(0)
            else:
                expect(dialog.locator("[data-vk-connect]")).to_have_count(0)
                expect(dialog.get_by_role("button", name="Разрешить доступ к переписке")).to_be_visible()
                expect(dialog).to_contain_text("непрочитанные")
                expect(dialog).to_contain_text("Без текста и вложений")
            assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            mockup(page, width, theme, "vk-t42-" + state)
            page.keyboard.press("Escape")
            expect(opener).to_be_focused()
            if state == "connected":
                expect(tile.locator(".settings-connector-pill--ok")).to_have_text("Подключено")
            if state == "renew":
                expect(tile.locator("[data-connector-attention-action]")).to_have_text("Обновить подключение")
            assert page.evaluate("document.documentElement.scrollWidth") <= width
        assert calls == [("vk", "GET", "tab=connections")] * 3
        assert page.evaluate("typeof window.fixtureVkRequested") == "undefined"
        browser.close()
