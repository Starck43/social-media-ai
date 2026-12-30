"""Unit tests for 1-click OAuth connections (Yandex Mail, Mail.ru, Yandex Calendar, Slack)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from bs4 import BeautifulSoup

from app.integrations.calendar.caldav import YandexCalendar
from app.integrations.catalog import CATALOG_VERSION, PROVIDERS, SLACK
from app.integrations.mail_check import CheckResult, build_xoauth2_string, check_mail
from app.services.calendar.contracts import CalendarError
from app.services.connections import provider_oauth as mod
from app.web.settings_connections import project_slack_connection
from tests.shared.settings_layout_fixtures import context as settings_context
from tests.shared.settings_layout_fixtures import environment as settings_env


def test_build_xoauth2_string_and_rejects_control_chars():
    raw = build_xoauth2_string("alice@yandex.ru", "tok-123")
    assert raw == b"user=alice@yandex.ru\x01auth=Bearer tok-123\x01\x01"
    with pytest.raises(ValueError):
        build_xoauth2_string("alice@yandex.ru\r\n", "tok-123")
    with pytest.raises(ValueError):
        build_xoauth2_string("alice@yandex.ru", "")


def test_check_mail_uses_xoauth2_for_oauth2_and_login_for_app_password(monkeypatch):
    calls: list[tuple[str, object]] = []

    class FakeIMAP:
        def __init__(self, host, address, port=993):
            calls.append(("init", (host, address, port)))

        def authenticate(self, mech, callback):
            calls.append(("authenticate", mech, callback(b"")))

        def login(self, user, pwd):
            calls.append(("login", user, pwd))

        def shutdown(self):
            calls.append(("shutdown", None))

    monkeypatch.setattr(
        "app.integrations.mail_check.acquire_outbound_target",
        lambda host, port, policy=None: SimpleNamespace(host=host, addresses=("93.158.134.3",)),
    )
    monkeypatch.setattr("app.integrations.mail_check._PinnedIMAP", FakeIMAP)

    res_oauth = check_mail("yandex_mail", "alice@yandex.ru", "ya-token-1", auth_method="oauth2")
    assert res_oauth == CheckResult("verified", "imap_authenticated")
    assert any(
        c[0] == "authenticate" and c[1] == "XOAUTH2" and c[2] == b"user=alice@yandex.ru\x01auth=Bearer ya-token-1\x01\x01"
        for c in calls
    )

    calls.clear()
    res_pwd = check_mail("yandex_mail", "alice@yandex.ru", "app-pass-1")
    assert res_pwd == CheckResult("verified", "imap_authenticated")
    assert ("login", "alice", "app-pass-1") in calls


def test_yandex_calendar_supports_oauth_token_header_and_basic_fallback():
    cal_oauth = YandexCalendar("", "", "/calendars/alice@yandex.ru/events-1/", oauth_token="ya-cal-token")
    assert cal_oauth.headers == {"Authorization": "OAuth ya-cal-token"}

    cal_basic = YandexCalendar("alice@yandex.ru", "app-secret", "/calendars/alice@yandex.ru/events-1/")
    assert cal_basic.headers["Authorization"].startswith("Basic ")

    with pytest.raises(CalendarError):
        YandexCalendar("", "", "/calendars/a/", oauth_token="bad\ntoken")


def test_provider_oauth_configured_rules(monkeypatch):
    monkeypatch.setattr(mod.settings, "PUBLIC_BASE_URL", "https://app.example.test", raising=False)
    monkeypatch.setattr(mod.settings, "YANDEX_DISK_CLIENT_ID", "ya-disk-id", raising=False)
    monkeypatch.setattr(mod.settings, "YANDEX_DISK_CLIENT_SECRET", SimpleNamespace(get_secret_value=lambda: "ya-disk-sec"), raising=False)
    monkeypatch.setattr(mod.settings, "YANDEX_MAIL_CLIENT_ID", "", raising=False)
    monkeypatch.setattr(mod.settings, "YANDEX_MAIL_CLIENT_SECRET", SimpleNamespace(get_secret_value=lambda: ""), raising=False)
    monkeypatch.setattr(mod.settings, "YANDEX_CALENDAR_CLIENT_ID", "", raising=False)
    monkeypatch.setattr(mod.settings, "YANDEX_CALENDAR_CLIENT_SECRET", SimpleNamespace(get_secret_value=lambda: ""), raising=False)
    monkeypatch.setattr(mod.settings, "MAILRU_OAUTH_CLIENT_ID", "mr-id", raising=False)
    monkeypatch.setattr(mod.settings, "MAILRU_OAUTH_CLIENT_SECRET", SimpleNamespace(get_secret_value=lambda: "mr-sec"), raising=False)
    monkeypatch.setattr(mod.settings, "SLACK_OAUTH_CLIENT_ID", "sl-id", raising=False)
    monkeypatch.setattr(mod.settings, "SLACK_OAUTH_CLIENT_SECRET", SimpleNamespace(get_secret_value=lambda: "sl-sec"), raising=False)

    assert mod.yandex_mail_oauth_configured() is False
    assert mod.yandex_calendar_oauth_configured() is False
    assert mod.mailru_mail_oauth_configured() is True
    assert mod.slack_oauth_configured() is True

    monkeypatch.setattr(mod.settings, "YANDEX_MAIL_CLIENT_ID", "mail-only")
    monkeypatch.setattr(mod.settings, "YANDEX_MAIL_CLIENT_SECRET", "mail-secret")

    # Loopback HTTP allowed for Yandex & Mail.ru, forbidden for Slack.
    monkeypatch.setattr(mod.settings, "PUBLIC_BASE_URL", "http://localhost:8000", raising=False)
    assert mod.yandex_mail_oauth_configured() is True
    assert mod.mailru_mail_oauth_configured() is True
    assert mod.slack_oauth_configured() is False


@pytest.mark.asyncio
async def test_start_provider_oauth_builds_pkce_and_slack_urls(monkeypatch):
    monkeypatch.setattr(mod.settings, "PUBLIC_BASE_URL", "https://app.example.test", raising=False)
    monkeypatch.setattr(mod.settings, "YANDEX_MAIL_CLIENT_ID", "ya-id", raising=False)
    monkeypatch.setattr(mod.settings, "YANDEX_MAIL_CLIENT_SECRET", SimpleNamespace(get_secret_value=lambda: "ya-sec"), raising=False)
    monkeypatch.setattr(mod.settings, "SLACK_OAUTH_CLIENT_ID", "sl-id", raising=False)
    monkeypatch.setattr(mod.settings, "SLACK_OAUTH_CLIENT_SECRET", SimpleNamespace(get_secret_value=lambda: "sl-sec"), raising=False)
    monkeypatch.setattr(mod, "_authorize_workspace_write", AsyncMock())

    ya_url = await mod.start_provider_oauth(provider_id="yandex_mail", tenant_id=1, actor_id=2, session_id="sess-1")
    assert ya_url.startswith("https://oauth.yandex.ru/authorize?")
    assert "code_challenge_method=S256" in ya_url
    assert "mail%3Aimap_ro" in ya_url

    slack_url = await mod.start_provider_oauth(provider_id="slack", tenant_id=1, actor_id=2, session_id="sess-1")
    assert slack_url.startswith("https://slack.com/oauth/v2/authorize?")
    assert "user_scope=" in slack_url
    assert "code_challenge=" not in slack_url


def test_slack_projection_accepts_oauth_saved_shape():
    exp = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    row = SimpleNamespace(
        id=44,
        label="Slack · Acme",
        provider_id=SLACK.id,
        auth_method=SLACK.auth_type,
        platform=SLACK.platform,
        schema_version=CATALOG_VERSION,
        account_key="T01ACME:U01ALICE",
        is_active=True,
        state="verified",
        config={
            "namespace": "T01ACME",
            "subject": "U01ALICE",
            "hostname": "acme.slack.com",
            "resources": ["C01GENERAL"],
        },
    )
    projected = project_slack_connection(
        row,
        "encrypted-fixture",
        transport_enabled=True,
        decode_bundle=lambda _: {
            "access_token": "xoxp-fixture",
            "scope": mod.SLACK_USER_SCOPE,
            "expires_at": exp,
        },
    )
    assert projected["usable_state"] == "connected"
    assert projected["hostname"] == "acme.slack.com"


def test_templates_render_one_click_oauth_and_preserve_manual_fallbacks():
    env = settings_env()
    ctx = settings_context("connections")

    # 1. Slack configured -> 1-click button; unconfigured -> existing fallback notice.
    slack_card = {"platform": "slack", "title": "Slack", "provider": PROVIDERS["slack"]}
    html_slack_on = env.get_template("web/_slack_connections.html").render(
        **ctx,
        card=slack_card,
        slack_connections=[],
        slack_oauth_configured=True,
        workspace_connection_write=True,
        settings_dialog=True,
    )
    assert 'action="/web/settings/slack-connections/oauth/start"' in html_slack_on
    assert "Подключить через Slack" in html_slack_on

    html_slack_off = env.get_template("web/_slack_connections.html").render(
        **ctx,
        card=slack_card,
        slack_connections=[],
        slack_oauth_configured=False,
        workspace_connection_write=True,
        settings_dialog=True,
    )
    assert "/web/settings/slack-connections/oauth/start" not in html_slack_off
    assert "временно недоступно" in html_slack_off

    # 2. The Yandex manual fallback is collapsed; Mail.ru behavior remains unchanged.
    for pid, expected_label in (("yandex_mail", "Войти через Яндекс ID"), ("mailru_mail", "Войти через Mail.ru")):
        mail_card = {
            "platform": "email",
            "card_key": pid,
            "title": PROVIDERS[pid].label,
            "provider": PROVIDERS[pid],
            "provider_forms": (PROVIDERS[pid],),
        }
        html_mail_oauth = env.get_template("web/_mail_connections.html").render(
            **ctx,
            card=mail_card,
            workspace_connection_rows=[],
            workspace_connection_write=True,
            yandex_mail_oauth_configured=(pid == "yandex_mail"),
            mailru_mail_oauth_configured=(pid == "mailru_mail"),
            settings_dialog=True,
            source_connect=pid,
        )
        assert f'action="/web/settings/mail-connections/{pid}/oauth/start"' in html_mail_oauth
        assert expected_label in html_mail_oauth
        manual = BeautifulSoup(html_mail_oauth, "html.parser").select('form[action="/web/settings/workspace-connections"]')
        if pid == "yandex_mail":
            (form,) = manual
            assert form.find_parent("details") is not None
            assert not form.find_parent("details").has_attr("open")
            assert form.select_one('input[type="password"]')
        else:
            assert not manual
            assert 'type="password"' not in html_mail_oauth

        html_mail_manual = env.get_template("web/_mail_connections.html").render(
            **ctx,
            card=mail_card,
            workspace_connection_rows=[],
            workspace_connection_write=True,
            yandex_mail_oauth_configured=False,
            mailru_mail_oauth_configured=False,
            settings_dialog=True,
            source_connect=pid,
        )
        assert 'action="/web/settings/workspace-connections"' in html_mail_manual

    # 3. Yandex Calendar OAuth2 replaces CalDAV app-password form when Yandex ID OAuth2 is configured.
    ycal_card = {"platform": "yandex_calendar", "title": "Яндекс Календарь", "provider": PROVIDERS["yandex_calendar"]}
    html_ycal_oauth = env.get_template("web/_yandex_calendar_connections.html").render(
        **ctx,
        card=ycal_card,
        calendar_connections=[],
        calendar_can_create=True,
        yandex_calendar_oauth_configured=True,
        yandex_calendar_discovery={"login": "", "items": []},
        settings_dialog=True,
    )
    assert 'action="/web/settings/calendar-connections/yandex/oauth/start"' in html_ycal_oauth
    assert "Подключить через Яндекс ID" in html_ycal_oauth
    manual = BeautifulSoup(html_ycal_oauth, "html.parser").select_one('form[action="/web/settings/calendar-connections/yandex/connect"]')
    assert manual.find_parent("details") is not None and not manual.find_parent("details").has_attr("open")
    assert manual.select_one('[formaction="/web/settings/calendar-connections/yandex/discover"]')
    assert manual.select_one('[name="app_password"]')

    html_ycal_manual = env.get_template("web/_yandex_calendar_connections.html").render(
        **ctx,
        card=ycal_card,
        calendar_connections=[],
        calendar_can_create=True,
        yandex_calendar_oauth_configured=False,
        yandex_calendar_discovery={"login": "", "items": []},
        settings_dialog=True,
    )
    assert 'formaction="/web/settings/calendar-connections/yandex/discover"' in html_ycal_manual
    assert 'action="/web/settings/calendar-connections/yandex/connect"' in html_ycal_manual
