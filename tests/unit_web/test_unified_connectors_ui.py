"""Unified connector dialog invariants: Yandex-Disk design, Google-only Gmail, custom UI, bottom disconnect."""

from __future__ import annotations

import re
import runpy

import pytest
from bs4 import BeautifulSoup

from app.integrations.catalog import WORKSPACE_PROVIDERS
from tests.shared.settings_layout_fixtures import ROOT, context, environment

__source_only__ = True

expand_mail_cards = runpy.run_path(str(ROOT / "app/web/settings_connector_cards.py"))["expand_mail_cards"]

CONNECTOR_TEMPLATES = (
    "app/web/templates/web/_source_connect_step.html",
    "app/web/templates/web/_source_connect_card.html",
    "app/web/templates/web/_settings_connector_management.html",
    "app/web/templates/web/_gmail_oauth_actions.html",
    "app/web/templates/web/_gmail_preview.html",
    "app/web/templates/web/_mail_connections.html",
    "app/web/templates/web/_google_calendar_connections.html",
    "app/web/templates/web/_yandex_calendar_connections.html",
    "app/web/templates/web/_calendar_connection_rows.html",
    "app/web/templates/web/_mailru_cloud_connections.html",
    "app/web/templates/web/_cloud_connection_rows.html",
    "app/web/templates/web/_slack_connections.html",
    "app/web/templates/web/onec.html",
    "app/web/templates/web/telegram_login.html",
)


def _mail_card(provider_id):
    raw = dict(platform="email", plan_allowed=True, provider_forms=WORKSPACE_PROVIDERS)
    cards = expand_mail_cards([raw], rows=[], can_write=True)
    return next(card for card in cards if card["card_key"] == provider_id)


def _assert_projected_tile(doc, key):
    # Production opens the inert template, then reads content.firstElementChild.
    template = doc.select_one("template[data-settings-mail-projection]")
    assert template is not None
    tile = template.find(recursive=False)
    assert tile is not None and tile.get("id") == f"conn-ws-{key}"


def test_connector_templates_use_custom_ui_and_no_legacy_controls():
    """No raw <select>, no legacy settings-connector-btn/quickbar, no inline style=."""
    for rel in CONNECTOR_TEMPLATES:
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "<select" not in src, f"Raw <select> found in {rel}; use popover_select/work_picker."
        assert "settings-connector-btn" not in src, f"Legacy button class in {rel}; use .ui-button."
        assert "settings-connector-quickbar" not in src, f"Legacy quickbar in {rel}."
        assert "settings-connector-subcard" not in src, f"Legacy subcard in {rel}; use .connector-row."
        assert not re.search(r"\bstyle\s*=", src), f"Inline style= found in {rel}."
        # Every checkbox/radio input must pair with choice_check()
        choice_inputs = re.findall(r'<input\b[^>]*type=["\'](?:checkbox|radio)["\'][^>]*>', src)
        if choice_inputs:
            assert "choice_check()" in src, f"Missing choice_check() in {rel}."
            assert "ui-choice-control" in src, f"Missing .ui-choice-control in {rel}."


@pytest.mark.parametrize(
    ("offer", "state", "account", "service_state"),
    [
        (True, "", "", "add"),
        (True, "verified", "user@gmail.test", "connected"),
        (True, "reauth", "", "renew"),
        (False, "reauth", "", "renew"),
        (False, "", "", "unavailable"),
    ],
)
def test_gmail_dialog_is_google_oauth_only_with_mailbox_menu(offer, state, account, service_state):
    """Gmail never renders email/password IMAP inputs; disconnect stays in the saved mailbox menu."""
    ctx = context("connections")
    card = _mail_card("gmail")
    card.update(
        gmail_oauth_offer=offer,
        gmail_oauth_state=state,
        gmail_oauth_account=account,
        gmail_oauth_tenant=ctx["tenant"].id,
        gmail_oauth_actor=ctx["user"].id,
        gmail_oauth_csrf="gmail-csrf",
    )
    html = (
        environment()
        .get_template("web/_source_connect_card.html")
        .render(
            **dict(ctx, workspace_connection_write=True, workspace_connection_rows=card["mail_accounts"]),
            card=card,
            source_connect="gmail",
            settings_dialog=True,
            service_state=service_state,
        )
    )
    doc = BeautifulSoup(html, "html.parser")
    assert not doc.select('input[type="password"], input[name="app_password"], input[name="account_login"]')
    assert not doc.select('form[action="/web/settings/workspace-connections"]')
    assert not doc.select("details[open], details form")
    assert not doc.select_one('a[href="https://myaccount.google.com/connections"]')
    _assert_projected_tile(doc, "gmail")
    forms = doc.select("form")
    expected = []
    if offer and state != "verified":
        expected.append("/settings/oauth/gmail/start")
    if state:
        expected.append("/settings/oauth/gmail/disconnect")
    assert [form["action"] for form in forms] == expected
    for form in forms:
        assert form["method"] == "post"
        assert {field["name"]: field["value"] for field in form.select("input")} == {
            "_csrf": "gmail-csrf",
            "tenant_id": str(ctx["tenant"].id),
            "actor_id": str(ctx["user"].id),
        }
    if state == "verified":
        assert doc.select_one(".connector-summary") is not None
        assert doc.select_one('.connector-summary [role="status"]').get_text(strip=True) == "Gmail подключён"
        assert doc.select_one("[data-gmail-connection] .connector-row-title bdi").get_text() == account
    if state:
        assert forms[-1]["action"] == "/settings/oauth/gmail/disconnect"
        assert forms[-1].find_parent(attrs={"data-connector-menu": True}) is not None and forms[-1].has_attr(
            "data-confirm"
        )
        btn = forms[-1].select_one("button")
        assert "ui-button-danger-quiet" in btn.get("class", [])


def test_single_content_dialogs_render_cloud_form_and_slack_menu():
    """Mail.ru Cloud shows the initial form; Slack keeps editing and revocation accessible in the row menu."""
    env = environment()
    ctx = context("connections")

    # Mail.ru Cloud with no folders: form is the only content -> no <details> wrapper
    cloud_html = env.get_template("web/_source_connect_card.html").render(
        **dict(
            ctx,
            workspace_connection_write=True,
            workspace_connection_rows=[],
            yandex_browse_csrf="cloud-csrf",
            mailru_cloud_email=ctx["user"].email,
        ),
        card=dict(platform="mailru_cloud", title="Облако Mail.ru", plan_allowed=True),
        source_connect="mailru_cloud",
        settings_dialog=True,
        service_state="add",
    )
    cloud_doc = BeautifulSoup(cloud_html, "html.parser")
    assert not cloud_doc.select("details")
    (cloud_form,) = cloud_doc.select("form")
    assert cloud_form["action"] == "/web/settings/mailru-cloud-connections/start"
    assert cloud_form["method"] == "post" and cloud_form.has_attr("data-connect-navigate")
    assert sorted(field["name"] for field in cloud_form.select("input")) == ["_csrf", "account", "password"]
    assert cloud_form.select_one('input[type="hidden"][name="_csrf"]')["value"] == "cloud-csrf"
    assert cloud_form.select_one('input[type="email"][name="account"][required]')["value"] == ctx["user"].email
    assert cloud_form.select_one('input[type="password"][name="password"][required]').get("value", "") == ""

    # Slack connected: channel editing and disconnect are scoped to the saved row.
    slack_html = env.get_template("web/_source_connect_card.html").render(
        **dict(
            ctx,
            workspace_connection_write=True,
            slack_transport_enabled=True,
            slack_oauth_configured=False,
            slack_connections=[
                {
                    "id": 91,
                    "label": "Acme Slack",
                    "state": "verified",
                    "usable_state": "connected",
                    "is_active": True,
                    "hostname": "acme.slack.com",
                    "namespace": "T01ACME",
                    "scopes": ["channels:read"],
                    "allowed_channels": ["C01GENERAL"],
                }
            ],
        ),
        card=dict(platform="slack", title="Slack", plan_allowed=True),
        source_connect="slack",
        settings_dialog=True,
        service_state="connected",
    )
    slack_doc = BeautifulSoup(slack_html, "html.parser")
    assert slack_doc.select_one(".connector-summary") is not None
    row = slack_doc.select_one('[data-slack-connection="91"]')
    assert row is not None
    channels_form = row.select_one('form[action="/web/settings/slack-connections/91/channels"]')
    assert channels_form.find_parent("details").has_attr("data-connector-editor")
    assert channels_form.find_parent("details").has_attr("hidden")
    menu = row.select_one("[data-connector-menu]")
    assert menu.select_one("[data-connector-edit]") is not None
    disconnect = menu.select_one('form[action="/web/settings/slack-connections/91/disconnect"]')
    assert disconnect.has_attr("data-confirm")
    assert "ui-button-danger-quiet" in disconnect.select_one("button").get("class", [])


def test_yandex_calendar_discovery_uses_custom_picker_not_native_select():
    """Yandex Calendar discovery renders work_picker instead of raw <select>."""
    env = environment()
    ctx = context("connections")
    html = env.get_template("web/_source_connect_card.html").render(
        **dict(
            ctx,
            calendar_can_create=True,
            calendar_can_update=True,
            calendar_can_delete=True,
            calendar_connections=[],
            yandex_calendar_oauth_configured=False,
            yandex_calendar_discovery={
                "login": "alice@yandex.ru",
                "items": [{"id": "/calendars/alice@yandex.ru/work/", "label": "Рабочий"}],
            },
        ),
        card=dict(platform="yandex_calendar", title="Яндекс Календарь", plan_allowed=True),
        source_connect="yandex_calendar",
        settings_dialog=True,
        service_state="add",
    )
    doc = BeautifulSoup(html, "html.parser")
    assert not doc.select("select")
    assert doc.select_one('[data-popover-select] [data-popover-option="/calendars/alice@yandex.ru/work/"]') is not None
    assert doc.select_one('input[name="calendar_id"][type="hidden"]') is not None


def test_oauth_connectors_hide_manual_password_forms_when_oauth_is_available():
    """When OAuth2 is available for Yandex Calendar, Yandex Mail, or Mail.ru, hide app-password/CalDAV forms."""
    env = environment()
    ctx = context("connections")

    # Yandex Calendar with OAuth2 enabled (both add and renew existing connection)
    ycal_html = env.get_template("web/_source_connect_card.html").render(
        **dict(
            ctx,
            calendar_can_create=True,
            calendar_can_update=True,
            calendar_can_delete=True,
            yandex_calendar_oauth_configured=True,
            calendar_connections=[
                {
                    "id": 72,
                    "provider": "yandex_calendar",
                    "auth_method": "oauth2",
                    "label": "Яндекс Календарь",
                    "state": "reauth",
                    "selected": True,
                    "calendar_id": "events-default",
                    "read_only": True,
                    "last_synced_at": None,
                    "last_error": "reauth_required",
                }
            ],
        ),
        card=dict(platform="yandex_calendar", title="Яндекс Календарь", plan_allowed=True),
        source_connect="yandex_calendar",
        settings_dialog=True,
        service_state="renew",
    )
    ycal_doc = BeautifulSoup(ycal_html, "html.parser")
    assert not ycal_doc.select('input[type="password"], input[name="app_password"]')
    assert not ycal_doc.select('form[action="/web/settings/calendar-connections/yandex/connect"]')
    oauth_forms = ycal_doc.select('form[action="/web/settings/calendar-connections/yandex/oauth/start"]')
    assert len(oauth_forms) == 2
    for form in oauth_forms:
        assert form.select_one('input[name="_csrf"]')
        assert not form.select('input[value="read_write"], input[name="write_consent"]')

    # Yandex Mail & Mail.ru with OAuth2 enabled
    for pid in ("yandex_mail", "mailru_mail"):
        card = _mail_card(pid)
        mail_html = env.get_template("web/_source_connect_card.html").render(
            **dict(
                ctx,
                workspace_connection_write=True,
                workspace_connection_rows=card["mail_accounts"],
                yandex_mail_oauth_configured=(pid == "yandex_mail"),
                mailru_mail_oauth_configured=(pid == "mailru_mail"),
            ),
            card=card,
            source_connect=pid,
            settings_dialog=True,
            service_state="add",
        )
        mail_doc = BeautifulSoup(mail_html, "html.parser")
        _assert_projected_tile(mail_doc, pid)
        assert not mail_doc.select('input[type="password"], form[action="/web/settings/workspace-connections"]')
        assert mail_doc.select_one(f'form[action="/web/settings/mail-connections/{pid}/oauth/start"]') is not None


@pytest.mark.parametrize("offered", [False, True])
def test_yandex_mail_reconnect_keeps_existing_row_and_only_offers_configured_registration(offered):
    ctx = context("connections")
    card = _mail_card("yandex_mail")
    row = dict(
        id=72,
        provider_id="yandex_mail",
        auth_method="oauth2",
        label="Тестовый ящик",
        account_login="test@example.test",
        state="reauth",
        state_label="Требуется вход",
        checked_at=None,
        check_detail=None,
        is_active=True,
    )
    card["mail_accounts"] = [row]
    html = (
        environment()
        .get_template("web/_source_connect_card.html")
        .render(
            **dict(
                ctx,
                workspace_connection_write=True,
                workspace_connection_rows=[row],
                yandex_mail_oauth_configured=offered,
            ),
            card=card,
            source_connect="yandex_mail",
            settings_dialog=True,
            service_state="renew",
        )
    )
    doc = BeautifulSoup(html, "html.parser")
    assert doc.select_one('[data-workspace-connection="72"]') is not None
    renew = doc.select_one('form[action="/web/settings/mail-connections/yandex_mail/oauth/start"]')
    if offered:
        assert renew.select_one('input[name="_csrf"]') is not None
        assert renew.select_one('input[name="connection_id"][value="72"]') is not None
        assert renew.get_text(" ", strip=True) == "Обновить подключение"
        assert "Яндекс ID" in renew.select_one("button")["aria-label"]
        assert renew.find_parent(attrs={"data-connector-menu": True})
    else:
        assert renew is None


@pytest.mark.parametrize("offered", [False, True])
def test_yandex_calendar_renewals_preserve_auth_method(offered):
    ctx = context("connections")
    rows = [
        {
            "id": 72,
            "provider": "yandex_calendar",
            "auth_method": "oauth2",
            "state": "reauth",
            "calendar_id": "019eb15f-5bb9-7a98-b605-e9a81961f7c4",
            "read_only": True,
        },
        {
            "id": 73,
            "provider": "yandex_calendar",
            "auth_method": "app_password",
            "state": "reauth",
            "calendar_id": "/calendars/fixture/manual/",
            "read_only": False,
        },
    ]
    html = (
        environment()
        .get_template("web/_source_connect_card.html")
        .render(
            **dict(
                ctx,
                calendar_can_create=True,
                calendar_can_update=True,
                calendar_can_delete=True,
                calendar_connections=rows,
                yandex_calendar_oauth_configured=offered,
            ),
            card=dict(platform="yandex_calendar", title="Яндекс Календарь", plan_allowed=True),
            source_connect="yandex_calendar",
            settings_dialog=True,
            service_state="renew",
        )
    )
    doc = BeautifulSoup(html, "html.parser")
    manual = doc.select_one('[data-calendar-connection="73"]')
    oauth = doc.select_one('[data-calendar-connection="72"]')
    assert manual.select_one(
        'form[action="/web/settings/calendar-connections/yandex/connect"] input[name="connection_id"][value="73"]'
    )
    assert not manual.select('form[action$="/oauth/start"]')
    assert not oauth.select('input[type="password"]')
    assert bool(oauth.select('form[action$="/oauth/start"] input[name="connection_id"][value="72"]')) is offered


def test_yandex_mail_can_repair_manual_row_even_with_oauth_offered():
    ctx = context("connections")
    card = _mail_card("yandex_mail")
    row = dict(
        id=73,
        provider_id="yandex_mail",
        auth_method="app_password",
        label="Почта",
        account_login="test@example.test",
        state="reauth",
        state_label="Требуется пароль",
        checked_at=None,
        check_detail=None,
        is_active=True,
    )
    card["mail_accounts"] = [row]
    html = (
        environment()
        .get_template("web/_source_connect_card.html")
        .render(
            **dict(
                ctx,
                workspace_connection_write=True,
                workspace_connection_rows=[row],
                workspace_providers=WORKSPACE_PROVIDERS,
                yandex_mail_oauth_configured=True,
            ),
            card=card,
            source_connect="yandex_mail",
            settings_dialog=True,
            service_state="renew",
        )
    )
    doc = BeautifulSoup(html, "html.parser")
    manual = doc.select_one('[data-workspace-connection="73"]')
    assert manual.select_one(
        'form[action="/web/settings/workspace-connections"] input[name="connection_id"][value="73"]'
    )
    assert manual.select_one('input[name="method"][value="app_password"]')
    assert manual.select_one('input[type="password"]')
