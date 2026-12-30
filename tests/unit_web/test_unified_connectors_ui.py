"""Unified connector dialog invariants: Yandex-Disk design, Google-only Gmail, custom UI, bottom disconnect."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from bs4 import BeautifulSoup

from app.integrations.catalog import WORKSPACE_PROVIDERS
from tests.shared.settings_layout_fixtures import ROOT, context, environment

__source_only__ = True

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
def test_gmail_dialog_is_google_oauth_only_with_bottom_disconnect(offer, state, account, service_state):
    """Gmail never renders email/password IMAP inputs; disconnect is uncollapsed at the bottom."""
    ctx = context("connections")
    card = dict(
        platform="email",
        card_key="gmail",
        title="Gmail",
        plan_allowed=True,
        provider_forms=tuple(p for p in WORKSPACE_PROVIDERS if p.id == "gmail"),
        gmail_oauth_offer=offer,
        gmail_oauth_state=state,
        gmail_oauth_account=account,
        gmail_oauth_tenant=7,
        gmail_oauth_actor=11,
        gmail_oauth_csrf="gmail-csrf",
    )
    html = (
        environment()
        .get_template("web/_source_connect_card.html")
        .render(
            **dict(ctx, workspace_connection_write=True, workspace_connection_rows=[]),
            card=card,
            source_connect="gmail",
            settings_dialog=True,
            service_state=service_state,
        )
    )
    doc = BeautifulSoup(html, "html.parser")
    assert not doc.select('input[type="password"], input[name="app_password"], input[name="account_login"]')
    assert not doc.select('form[action="/web/settings/workspace-connections"]')
    assert not doc.select("details")
    if state == "verified":
        assert doc.select_one(".connector-summary") is not None
        assert "Gmail подключён" in doc.get_text()
    if state:
        forms = doc.select("form")
        assert forms[-1]["action"] == "/settings/oauth/gmail/disconnect"
        assert forms[-1].find_parent(class_="connector-danger-footer") is not None
        btn = forms[-1].select_one("button")
        assert "ui-button-danger-quiet" in btn.get("class", [])


def test_single_content_dialogs_render_expanded_and_disconnect_at_bottom():
    """Mail.ru Cloud (empty) and Slack (connected) render their primary content without <details>, with disconnect last."""
    env = environment()
    ctx = context("connections")

    # Mail.ru Cloud with no folders: form is the only content -> no <details> wrapper
    cloud_html = env.get_template("web/_source_connect_card.html").render(
        **dict(ctx, workspace_connection_write=True, workspace_connection_rows=[]),
        card=dict(platform="mailru_cloud", title="Облако Mail.ru", plan_allowed=True),
        source_connect="mailru_cloud",
        settings_dialog=True,
        service_state="add",
    )
    cloud_doc = BeautifulSoup(cloud_html, "html.parser")
    assert not cloud_doc.select("details")
    assert cloud_doc.select_one('form[action="/web/settings/cloud-connections/mailru"]') is not None

    # Slack connected: allowed channels form is directly visible; disconnect is the last form in the row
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
    assert channels_form is not None and channels_form.find_parent("details") is None
    row_forms = row.select("form")
    assert row_forms[-1]["action"] == "/web/settings/slack-connections/91/disconnect"
    assert row_forms[-1].find_parent(class_="connector-row-danger") is not None
    assert "ui-button-danger-quiet" in row_forms[-1].select_one("button").get("class", [])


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
    assert ycal_doc.select('form[action="/web/settings/calendar-connections/yandex/oauth/start"]')

    # Yandex Mail & Mail.ru with OAuth2 enabled
    for pid in ("yandex_mail", "mailru_mail"):
        provider = next(p for p in WORKSPACE_PROVIDERS if p.id == pid)
        mail_html = env.get_template("web/_source_connect_card.html").render(
            **dict(
                ctx,
                workspace_connection_write=True,
                workspace_connection_rows=[],
                yandex_mail_oauth_configured=(pid == "yandex_mail"),
                mailru_mail_oauth_configured=(pid == "mailru_mail"),
            ),
            card=dict(
                platform="email",
                card_key=pid,
                title=provider.label,
                plan_allowed=True,
                provider=provider,
                provider_forms=(provider,),
            ),
            source_connect=pid,
            settings_dialog=True,
            service_state="add",
        )
        mail_doc = BeautifulSoup(mail_html, "html.parser")
        assert not mail_doc.select('input[type="password"], form[action="/web/settings/workspace-connections"]')
        assert mail_doc.select_one(f'form[action="/web/settings/mail-connections/{pid}/oauth/start"]') is not None
