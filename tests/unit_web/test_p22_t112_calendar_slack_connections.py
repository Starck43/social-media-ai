"""P22-T112: Google Calendar, Yandex Calendar (CalDAV), and Slack UI/UX & routes."""

from __future__ import annotations

import ast
import sys
import time
import types
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from xml.etree import ElementTree

import pytest
from bs4 import BeautifulSoup
from fastapi.responses import HTMLResponse, RedirectResponse

from app.integrations.catalog import PROVIDERS
from tests.shared.settings_layout_fixtures import context as settings_context
from tests.shared.settings_layout_fixtures import environment as settings_env
from tests.source_import_isolation import load_isolated_source
from tests.unit_web.test_p22_t48_source_management import _table_context
from tests.unit_web.test_p22_t103_source_detail import render as render_source_template

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]

_fake_oauth_state = types.ModuleType("app.integrations.oauth.state")
_fake_oauth_state.DEFAULT_STATE_TTL_SECONDS = 600
source_return = load_isolated_source(
    "app.integrations.oauth.source_return",
    ROOT / "app/integrations/oauth/source_return.py",
    {"app.integrations.oauth.state": _fake_oauth_state},
)

_fake_deps = types.ModuleType("app.web.deps")
_fake_deps.perms_can = lambda req, res, act: (res, act) in getattr(req.state, "allowed_perms", set())
_settings_connections = load_isolated_source(
    "_p22_t112_settings_connections",
    ROOT / "app/web/settings_connections.py",
    {"app.web.deps": _fake_deps},
)
normalize_yandex_calendars = _settings_connections.normalize_yandex_calendars
read_yandex_calendar_discovery = _settings_connections.read_yandex_calendar_discovery
store_yandex_calendar_discovery = _settings_connections.store_yandex_calendar_discovery
clear_yandex_calendar_discovery = _settings_connections.clear_yandex_calendar_discovery
project_slack_connection = _settings_connections.project_slack_connection


def _load_source_connect_pure(monkeypatch):
    """Load pure state functions from app/web/source_connect.py without DB/greenlet deps."""
    src_path = ROOT / "app/web/source_connect.py"
    tree = ast.parse(src_path.read_text(), filename=str(src_path))
    wanted = {"google_calendar_oauth_configured", "calendar_state", "slack_state"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    fake_settings = NS(
        GOOGLE_CALENDAR_CLIENT_ID="",
        GOOGLE_CALENDAR_CLIENT_SECRET=NS(get_secret_value=lambda: ""),
        PUBLIC_BASE_URL="",
    )
    origin = load_isolated_source("_p22_t112_google_origin", ROOT / "app/integrations/oauth/google_origin.py", {})
    ns = {"settings": fake_settings, "google_origin": origin.google_origin}
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])),
            str(src_path),
            "exec",
        ),
        ns,
    )
    return ns, fake_settings


def _load_settings_route_handlers():
    """Compile the P22-T112 route handlers from app/web/settings.py with minimal test doubles."""
    src_path = ROOT / "app/web/settings.py"
    tree = ast.parse(src_path.read_text(), filename=str(src_path))
    wanted = {
        "_private_redirect",
        "_calendar_actor_scope",
        "_connection_form_id",
        "_calendar_back_url",
        "google_calendar_start",
        "yandex_calendar_discover",
        "yandex_calendar_connect",
        "calendar_connection_choose",
        "calendar_connection_sync",
        "calendar_connection_disconnect",
        "slack_connection_update_channels",
        "slack_connection_disconnect",
    }
    nodes = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in wanted:
            clean = ast.copy_location(
                type(node)(
                    name=node.name,
                    args=node.args,
                    body=node.body,
                    decorator_list=[],
                    returns=node.returns,
                    type_comment=node.type_comment,
                ),
                node,
            )
            nodes.append(clean)

    flashes: list[tuple[str, str]] = []

    class _DummyRequest:
        pass

    ns = {
        "Request": _DummyRequest,
        "HTMLResponse": HTMLResponse,
        "RedirectResponse": RedirectResponse,
        "BACK": "/web/settings",
        "_GCAL_SETTINGS": "/web/settings?tab=connections#conn-ws-google_calendar",
        "_YCAL_SETTINGS": "/web/settings?tab=connections#conn-ws-yandex_calendar",
        "_SLACK_SETTINGS": "/web/settings?tab=connections#conn-ws-slack",
        "_store_yandex_calendar_discovery": store_yandex_calendar_discovery,
        "_clear_yandex_calendar_discovery": clear_yandex_calendar_discovery,
        "add_flash": lambda req, kind, msg: flashes.append((kind, msg)),
        "ensure_csrf": lambda req, token: token == "valid-csrf",
        "perms_can": lambda req, res, act: (res, act) in getattr(req.state, "allowed_perms", set()),
        "_personal_access": lambda req: bool(getattr(req.state, "personal_access", True)),
        "_cloud_form": AsyncMock(return_value={}),
    }
    exec(
        compile(
            ast.fix_missing_locations(
                ast.Module(
                    body=[
                        ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
                        *nodes,
                    ],
                    type_ignores=[],
                )
            ),
            str(src_path),
            "exec",
        ),
        ns,
    )
    return ns, flashes


def _actor_request(
    *, tenant_id=12, user_id=42, allowed_perms=None, personal_access=True, query_params=None, session=None
):
    return NS(
        query_params=query_params or {},
        session={} if session is None else session,
        state=NS(
            tenant_id=tenant_id,
            web_user=NS(id=user_id, is_active=True, username=f"user-{user_id}"),
            allowed_perms=set(allowed_perms or set()),
            personal_access=personal_access,
        ),
    )


def _install_fake_calendar_modules(monkeypatch, service_mock):
    class CalendarError(Exception):
        pass

    class ReauthRequired(CalendarError):
        pass

    class PlannerConflict(Exception):
        pass

    class PlannerUnavailable(Exception):
        pass

    class OAuthFlowError(Exception):
        pass

    class GoogleConnect:
        def __init__(self, *, connection_id=None, calendar_id="primary", read_only=True, write_consent=False):
            if not calendar_id or len(calendar_id) > 500:
                raise ValueError("bad_calendar_id")
            if not read_only and not write_consent:
                raise ValueError("write_consent_required")
            self.connection_id = connection_id
            self.calendar_id = calendar_id
            self.read_only = read_only
            self.write_consent = write_consent

    class YandexDiscovery:
        def __init__(self, *, login="", app_password=""):
            if not login or not app_password:
                raise ValueError("missing_credentials")
            self.login = login
            self.app_password = app_password

    class YandexConnect(YandexDiscovery):
        def __init__(
            self, *, connection_id=None, login="", app_password="", calendar_id="", read_only=True, write_consent=False
        ):
            super().__init__(login=login, app_password=app_password)
            if not calendar_id or not calendar_id.startswith("/"):
                raise ValueError("bad_calendar_id")
            if not read_only and not write_consent:
                raise ValueError("write_consent_required")
            self.connection_id = connection_id
            self.calendar_id = calendar_id
            self.read_only = read_only
            self.write_consent = write_consent

    @contextmanager
    def _tenant_scope(tid):
        yield tid

    def _mod(name, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        monkeypatch.setitem(sys.modules, name, m)
        return m

    _mod("app.core.permissions", set_current_user=lambda user: None)
    _mod("app.core.tenant_context", tenant_scope=_tenant_scope)
    _mod("app.integrations.oauth.service", OAuthFlowError=OAuthFlowError)
    monkeypatch.setitem(sys.modules, "app.integrations.oauth.source_return", source_return)
    _mod(
        "app.services.calendar.contracts",
        CalendarError=CalendarError,
        ReauthRequired=ReauthRequired,
        GoogleConnect=GoogleConnect,
        YandexDiscovery=YandexDiscovery,
        YandexConnect=YandexConnect,
    )
    _mod("app.services.calendar.service", calendar_service=service_mock)
    _mod("app.services.planner.tasks", PlannerConflict=PlannerConflict, PlannerUnavailable=PlannerUnavailable)
    return NS(
        CalendarError=CalendarError,
        ReauthRequired=ReauthRequired,
        PlannerConflict=PlannerConflict,
        OAuthFlowError=OAuthFlowError,
    )


def _valid_slack_row(**overrides):
    base = dict(
        id=91,
        label="Slack",
        provider_id="slack",
        auth_method="oauth2_user",
        platform="slack",
        schema_version=PROVIDERS["slack"].version if hasattr(PROVIDERS["slack"], "version") else 1,
        account_key="T01ACME:U01ALICE",
        is_active=True,
        state="verified",
        config={
            "hostname": "acme.slack.com",
            "namespace": "T01ACME",
            "subject": "U01ALICE",
            "resources": ["C01GENERAL", "G02OPS"],
        },
    )
    base.update(overrides)
    return NS(**base)


def test_catalog_icons_and_metadata_for_calendars_and_slack():
    for provider_id, expected_category in (
        ("google_calendar", "calendar"),
        ("yandex_calendar", "calendar"),
        ("slack", "social"),
    ):
        provider = PROVIDERS[provider_id]
        assert provider.category_key == expected_category
        assert provider.description and provider.setup_hint and provider.auth_protocol
        assert provider.icon_asset.startswith("icons/providers/")
        icon_file = ROOT / "app/static" / provider.icon_asset
        assert icon_file.is_file()
        raw_svg = icon_file.read_text()
        assert "<script" not in raw_svg.lower()
        assert "href=" not in raw_svg.lower()
        assert ElementTree.fromstring(raw_svg).tag == "{http://www.w3.org/2000/svg}svg"


def test_source_connect_calendar_and_slack_states_fail_closed(monkeypatch):
    ns, fake_settings = _load_source_connect_pure(monkeypatch)
    gcal_ready = ns["google_calendar_oauth_configured"]
    cal_state = ns["calendar_state"]
    sl_state = ns["slack_state"]

    assert gcal_ready() is False
    fake_settings.GOOGLE_CALENDAR_CLIENT_ID = "cid"
    fake_settings.GOOGLE_CALENDAR_CLIENT_SECRET = NS(get_secret_value=lambda: "sec")
    fake_settings.PUBLIC_BASE_URL = "http://localhost:8000"
    assert gcal_ready() is True
    fake_settings.PUBLIC_BASE_URL = "http://app.example.com"
    assert gcal_ready() is False
    fake_settings.PUBLIC_BASE_URL = "https://app.example.com"
    assert gcal_ready() is True

    # Google Calendar unconfigured -> unavailable when no active connection
    assert cal_state("google_calendar", [], True, oauth_configured=False) == "unavailable"
    assert cal_state("google_calendar", [], True, oauth_configured=True) == "add"
    assert cal_state("google_calendar", [], False, oauth_configured=True) == "unavailable"
    assert (
        cal_state(
            "google_calendar",
            [{"provider_id": "google_calendar", "is_active": True, "state": "verified"}],
            False,
            oauth_configured=False,
        )
        == "connected"
    )
    assert (
        cal_state(
            "google_calendar",
            [{"provider_id": "google_calendar", "is_active": True, "state": "reauth"}],
            True,
            oauth_configured=True,
        )
        == "renew"
    )
    assert (
        cal_state(
            "google_calendar",
            [{"provider_id": "google_calendar", "is_active": True, "state": "reauth"}],
            True,
            oauth_configured=False,
        )
        == "unavailable"
    )

    # Yandex Calendar does not depend on Google OAuth env
    assert cal_state("yandex_calendar", [], True) == "add"
    assert cal_state("yandex_calendar", [], False) == "unavailable"
    assert (
        cal_state("yandex_calendar", [{"provider_id": "yandex_calendar", "is_active": True, "state": "verified"}], True)
        == "connected"
    )

    # Slack distinguishes usable access (transport_enabled=True) from saved authorization (transport_enabled=False)
    assert sl_state([], True, transport_enabled=False, oauth_configured=False) == "unavailable"
    assert sl_state([], True, transport_enabled=True, oauth_configured=True) == "add"
    assert (
        sl_state(
            [{"provider_id": "slack", "is_active": True, "state": "verified", "usable_state": "saved"}],
            True,
            transport_enabled=False,
            oauth_configured=False,
        )
        == "saved"
    )
    assert (
        sl_state(
            [{"provider_id": "slack", "is_active": True, "state": "verified", "usable_state": "saved"}],
            False,
            transport_enabled=False,
            oauth_configured=False,
        )
        == "unavailable"
    )
    assert (
        sl_state(
            [{"provider_id": "slack", "is_active": True, "state": "verified", "usable_state": "connected"}],
            True,
            transport_enabled=False,
            oauth_configured=False,
        )
        == "saved"
    )
    assert (
        sl_state(
            [{"provider_id": "slack", "is_active": True, "state": "verified", "usable_state": "connected"}],
            True,
            transport_enabled=True,
            oauth_configured=False,
        )
        == "connected"
    )
    assert (
        sl_state(
            [{"provider_id": "slack", "is_active": True, "state": "reauth", "usable_state": "reauth"}],
            True,
            transport_enabled=True,
            oauth_configured=False,
        )
        == "unavailable"
    )


def test_project_slack_connection_matches_gateway_and_never_exposes_credentials():
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    future_iso = (now + timedelta(hours=2)).isoformat()
    past_iso = (now - timedelta(minutes=5)).isoformat()
    secret_token = "xoxp-super-secret-slack-token-123"

    def _decode_valid(_enc):
        return {
            "access_token": secret_token,
            "refresh_token": "xoxe-refresh-secret",
            "scope": "channels:read,channels:history groups:read",
            "expires_at": future_iso,
        }

    row = _valid_slack_row()

    # Without transport: verified + valid token => saved (NEVER connected)
    saved = project_slack_connection(
        row,
        "enc-blob",
        transport_enabled=False,
        decode_bundle=_decode_valid,
        now=now,
    )
    assert saved["usable_state"] == "saved"
    assert saved["transport_enabled"] is False
    assert saved["scopes"] == ["channels:history", "channels:read", "groups:read"]
    assert saved["resources"] == ["C01GENERAL", "G02OPS"]
    assert saved["expires_at"] == future_iso
    assert saved["token_expired"] is False
    assert secret_token not in str(saved)
    assert "refresh_token" not in saved
    assert "access_token" not in saved

    # With transport enabled: verified + valid token => connected
    connected = project_slack_connection(
        row,
        "enc-blob",
        transport_enabled=True,
        decode_bundle=_decode_valid,
        now=now,
    )
    assert connected["usable_state"] == "connected"
    assert connected["transport_enabled"] is True

    # Expired token => reauth even if row.state == "verified" and transport_enabled == True
    expired = project_slack_connection(
        row,
        "enc-blob",
        transport_enabled=True,
        decode_bundle=lambda _enc: {
            "access_token": secret_token,
            "scope": "channels:read",
            "expires_at": past_iso,
        },
        now=now,
    )
    assert expired["usable_state"] == "reauth"
    assert expired["token_expired"] is True

    # Missing secret or mismatched account_key => reauth fail-closed
    missing_secret = project_slack_connection(row, None, transport_enabled=True, decode_bundle=_decode_valid, now=now)
    assert missing_secret["usable_state"] == "reauth"

    bad_account = project_slack_connection(
        _valid_slack_row(account_key="WRONG:KEY"),
        "enc-blob",
        transport_enabled=True,
        decode_bundle=_decode_valid,
        now=now,
    )
    assert bad_account["usable_state"] == "reauth"

    disabled = project_slack_connection(
        _valid_slack_row(is_active=False, state="disabled"),
        "enc-blob",
        transport_enabled=True,
        decode_bundle=_decode_valid,
        now=now,
    )
    assert disabled["usable_state"] == "disabled"


def test_settings_connections_renders_calendars_renewal_yandex_select_and_honest_slack():
    ctx = settings_context("connections")
    ctx["connections"] = [
        dict(
            platform=pid,
            provider=PROVIDERS[pid],
            title=PROVIDERS[pid].label,
            purpose=PROVIDERS[pid].description,
            is_oauth=False,
            status=None,
            manual_kinds=[],
            rows=[],
            details=None,
        )
        for pid in ("google_calendar", "yandex_calendar", "slack")
    ]
    ctx.update(
        google_calendar_oauth_configured=True,
        calendar_can_create=True,
        calendar_can_update=True,
        calendar_can_delete=True,
        calendar_selected_connection_id=71,
        calendar_connections=[
            {
                "id": 71,
                "provider": "google_calendar",
                "label": "Google Work",
                "state": "reauth",
                "selected": True,
                "calendar_id": "primary",
                "read_only": True,
                "last_synced_at": "2026-06-01T10:00:00Z",
                "last_error": "reauth_required",
            },
            {
                "id": 72,
                "provider": "yandex_calendar",
                "auth_method": "app_password",
                "label": "Яндекс CalDAV",
                "state": "reauth",
                "selected": False,
                "calendar_id": "/calendars/alice@yandex.ru/events-1/",
                "read_only": True,
                "last_synced_at": None,
                "last_error": "reauth_required",
            },
            {
                "id": 73,
                "provider": "google_calendar",
                "label": "Google Personal",
                "state": "verified",
                "selected": False,
                "calendar_id": "team@group.calendar.google.com",
                "read_only": True,
                "last_synced_at": "2026-06-01T10:00:00Z",
                "last_error": None,
            },
        ],
        yandex_calendar_discovery={
            "login": "alice@yandex.ru",
            "items": [{"id": "/calendars/alice@yandex.ru/events-1/", "label": "Рабочий"}],
        },
        workspace_connection_write=True,
        slack_connections=[
            {
                "id": 91,
                "label": "Slack",
                "state": "verified",
                "usable_state": "saved",
                "is_active": True,
                "hostname": "acme.slack.com",
                "namespace": "T01ACME",
                "scopes": ["channels:read", "channels:history"],
                "resources": ["C01GENERAL", "G02OPS"],
                "expires_at": "2026-06-01T14:00:00+00:00",
                "token_expired": False,
                "transport_enabled": False,
            }
        ],
        slack_transport_enabled=False,
        slack_oauth_configured=False,
    )
    html = settings_env().get_template("web/settings.html").render(**ctx)
    assert 'data-connector-filter="calendar"' in html
    assert "Календари" in html
    page = BeautifulSoup(html, "html.parser")
    for provider in ("google_calendar", "yandex_calendar", "slack"):
        mark = page.select_one(
            f'[data-connector-platform="{provider}"] .settings-connector-mark[data-mark="{provider}"]'
        )
        assert mark is not None and mark.get("aria-hidden") == "true"
        assert mark.find("svg", recursive=False) is not None

    assert not page.select_one("[data-connector-platform] form")
    assert "Авторизация сохранена (1)" in html
    html = "".join(
        settings_env()
        .get_template("web/_source_connect_card.html")
        .render(
            **ctx,
            card={**item, "plan_allowed": True},
            source_connect=item["platform"],
            settings_dialog=True,
            service_state="saved" if item["platform"] == "slack" else "renew",
        )
        for item in ctx["connections"]
    )

    # Google Calendar start form + in-place renewal form bound to connection_id=71 & immutable calendar_id
    assert 'action="/web/settings/calendar-connections/google/start"' in html
    gcal = BeautifulSoup(html, "html.parser")
    gcal_renew = gcal.select_one('form[data-calendar-renew="71"]')
    assert gcal_renew.find_parent("details") is None
    assert gcal_renew.select_one('input[name="connection_id"]')["value"] == "71"
    assert gcal_renew.select_one('input[type="hidden"][name="calendar_id"]')["value"] == "primary"
    assert 'action="/web/settings/calendar-connections/71/disconnect"' in html
    assert 'action="/web/settings/calendar-connections/73/sync"' in html
    assert 'action="/web/settings/calendar-connections/73/choose"' in html

    # Yandex Calendar in-place renewal bound to connection_id=72 & immutable calendar_id
    assert BeautifulSoup(html, "html.parser").select_one('details[data-calendar-renew="72"][open]')
    ycal_renew = html.split('data-calendar-renew="72"', 1)[1].split("</details>", 1)[0]
    assert 'name="connection_id" value="72"' in ycal_renew
    assert 'type="hidden" name="calendar_id" value="/calendars/alice@yandex.ru/events-1/"' in ycal_renew
    assert 'name="app_password"' in ycal_renew

    # Yandex CalDAV discovery select maps {id, label} from caldav.py:142 & never echoes password
    assert 'formaction="/web/settings/calendar-connections/yandex/discover"' in html
    discovery = BeautifulSoup(html, "html.parser")
    option = discovery.select_one('[data-popover-option="/calendars/alice@yandex.ru/events-1/"]')
    assert option is not None and "Рабочий (/calendars/alice@yandex.ru/events-1/)" in option.get_text(strip=True)
    assert discovery.select_one(
        'input[name="calendar_id"][type="hidden"][value="/calendars/alice@yandex.ru/events-1/"]'
    )
    pwd_parts = html.split('name="app_password"')
    assert len(pwd_parts) >= 2
    for chunk in pwd_parts[1:]:
        assert "value=" not in chunk.split(">", 1)[0]

    # A saved grant is not a verified transport; diagnostic metadata stays out of Settings.
    assert "транспорт Slack на сервере не активен" in html
    assert "channels:read" not in html
    assert "2026-06-01T14:00:00+00:00" not in html
    assert "acme.slack.com" in html
    assert "T01ACME" not in html
    assert 'action="/web/settings/slack-connections/91/channels"' in html
    assert 'value="C01GENERAL, G02OPS"' in html
    assert 'action="/web/settings/slack-connections/91/disconnect"' in html
    assert "Подключение нового рабочего пространства Slack временно недоступно" in html
    assert "/web/settings/slack-connections/oauth/start" not in html


def test_settings_hides_google_calendar_form_when_oauth_unconfigured():
    ctx = settings_context("connections")
    ctx["connections"] = [
        dict(
            platform="google_calendar",
            provider=PROVIDERS["google_calendar"],
            title="Google Календарь",
            purpose=PROVIDERS["google_calendar"].description,
            is_oauth=False,
            status=None,
            manual_kinds=[],
            rows=[],
            details=None,
        )
    ]
    ctx.update(google_calendar_oauth_configured=False, calendar_can_create=True)
    html = settings_env().get_template("web/settings.html").render(**ctx)
    assert "/web/settings/calendar-connections/google/start" not in html
    html = (
        settings_env()
        .get_template("web/_source_connect_card.html")
        .render(
            **ctx,
            card={**ctx["connections"][0], "plan_allowed": True},
            source_connect="google_calendar",
            settings_dialog=True,
            service_state="unavailable",
        )
    )
    assert "/web/settings/calendar-connections/google/start" not in html
    status = BeautifulSoup(html, "html.parser").find(
        "p", role="status", string=lambda text: text and "Google Calendar" in text
    )
    assert status and "временно недоступно" in status.text and "администратору" in status.text


@pytest.mark.parametrize("platform", ["google_calendar", "yandex_calendar", "slack"])
def test_sources_sidebar_and_in_place_dialog_cards_render_cleanly(platform):
    connectors = [
        NS(platform="google_calendar", title="Google Календарь"),
        NS(platform="yandex_calendar", title="Яндекс Календарь"),
        NS(platform="slack", title="Slack"),
    ]
    sources_html = render_source_template(
        "sources",
        **_table_context(
            connectors=connectors,
            connector_states={
                "google_calendar": "add",
                "yandex_calendar": "connected",
                "slack": "saved",
            },
        ),
    )
    # Q-25 excludes even connected services when there are no collection sources.
    assert f'data-source-connect="{platform}"' not in sources_html
    assert "Другие сервисы" not in sources_html

    # Dialog fragment when connected must follow P22-T110 confirmation contract
    dialog_html = render_source_template(
        "_source_connect_card",
        request=NS(headers={"X-Source-Connect": platform}),
        source_connect=platform,
        service_state="connected",
        card=NS(plan_allowed=True, platform=platform, title=PROVIDERS[platform].label, status=None, purpose=""),
        google_calendar_oauth_configured=True,
        calendar_can_create=True,
        calendar_can_update=True,
        calendar_can_delete=True,
        calendar_connections=[
            {
                "id": 71,
                "provider": "google_calendar",
                "label": "Google Work",
                "state": "reauth",
                "selected": True,
                "calendar_id": "primary",
                "read_only": True,
                "last_synced_at": None,
                "last_error": "reauth_required",
            }
        ],
        yandex_calendar_discovery={
            "login": "alice@yandex.ru",
            "items": [{"id": "/calendars/alice@yandex.ru/events-1/", "label": "Рабочий"}],
        },
        workspace_connection_rows=[],
        workspace_connection_write=True,
        slack_connections=[],
        slack_transport_enabled=True,
        slack_oauth_configured=False,
        flashes=[],
    )
    assert dialog_html.count('class="source-connect-success"') == 1
    assert "Сервис подключён" in dialog_html
    assert 'data-service-state="connected"' in dialog_html
    assert "Управление подключениями" in dialog_html
    if platform == "google_calendar":
        assert 'action="/web/settings/calendar-connections/google/start?from_sources=1"' in dialog_html
        assert "data-connect-external" in dialog_html
        assert 'name="connection_id" value="71"' in dialog_html
    elif platform == "yandex_calendar":
        assert 'formaction="/web/settings/calendar-connections/yandex/discover"' in dialog_html
        assert 'data-popover-option="/calendars/alice@yandex.ru/events-1/"' in dialog_html
        assert "Рабочий (/calendars/alice@yandex.ru/events-1/)" in dialog_html

    # Slack in "saved" state (without transport) MUST NOT claim "Сервис подключён"
    if platform == "slack":
        saved_dialog = render_source_template(
            "_source_connect_card",
            request=NS(headers={"X-Source-Connect": "slack"}),
            source_connect="slack",
            service_state="saved",
            card=NS(plan_allowed=True, platform="slack", title="Slack", status=None, purpose=""),
            workspace_connection_rows=[],
            workspace_connection_write=True,
            slack_connections=[
                {
                    "id": 91,
                    "label": "Slack",
                    "state": "verified",
                    "usable_state": "saved",
                    "is_active": True,
                    "hostname": "acme.slack.com",
                    "namespace": "T01ACME",
                    "scopes": ["channels:read"],
                    "resources": ["C01GENERAL"],
                    "expires_at": "2026-06-01T14:00:00+00:00",
                    "token_expired": False,
                    "transport_enabled": False,
                }
            ],
            slack_transport_enabled=False,
            slack_oauth_configured=False,
            flashes=[],
        )
        assert "Сервис подключён" not in saved_dialog
        assert 'data-service-state="saved"' in saved_dialog
        assert "Авторизация сохранена, но транспорт Slack на сервере не активен" in saved_dialog


def test_discovery_store_is_actor_scoped_bounded_expires_and_drops_secrets(monkeypatch):
    _settings_connections._YCAL_DISCOVERY_STORE.clear()
    mapped = store_yandex_calendar_discovery(
        12,
        42,
        "alice@yandex.ru",
        [{"id": "/calendars/alice/events-1/", "label": "Рабочий", "app_password": "secret-should-not-stick"}],
    )
    assert mapped == [{"id": "/calendars/alice/events-1/", "label": "Рабочий"}]
    assert "secret-should-not-stick" not in str(_settings_connections._YCAL_DISCOVERY_STORE)

    # Same (tenant, actor) sees discovery; another tenant or actor gets empty
    assert read_yandex_calendar_discovery(12, 42) == {
        "login": "alice@yandex.ru",
        "items": [{"id": "/calendars/alice/events-1/", "label": "Рабочий"}],
    }
    assert read_yandex_calendar_discovery(12, 99) == {"login": "", "items": []}
    assert read_yandex_calendar_discovery(99, 42) == {"login": "", "items": []}

    # Expires after TTL
    expires = float(_settings_connections._YCAL_DISCOVERY_STORE[(12, 42)]["expires"])
    monkeypatch.setattr(time, "time", lambda: expires + 10)
    assert read_yandex_calendar_discovery(12, 42) == {"login": "", "items": []}
    assert (12, 42) not in _settings_connections._YCAL_DISCOVERY_STORE

    # Normalizer rejects malformed items and ignores unknown fields
    assert normalize_yandex_calendars([{"id": "", "label": "Empty"}, {"id": "/c/1/", "label": "OK"}, "bad"]) == [
        {"id": "/c/1/", "label": "OK"}
    ]


async def test_google_calendar_start_route_checks_csrf_perms_consent_renewal_and_source_return(monkeypatch):
    ns, flashes = _load_settings_route_handlers()
    service = NS(
        connect_google=AsyncMock(
            return_value={"authorize_url": "https://accounts.google.com/o/oauth2/v2/auth?state=gcal-state-1"}
        )
    )
    excs = _install_fake_calendar_modules(monkeypatch, service)

    # 1. Invalid CSRF -> 403
    req = _actor_request(allowed_perms={("plannertask", "create")})
    ns["_cloud_form"].return_value = {"_csrf": "bad"}
    resp = await ns["google_calendar_start"](req)
    assert resp.status_code == 403

    # 2. Missing plannertask:create -> 403
    req = _actor_request(allowed_perms=set())
    ns["_cloud_form"].return_value = {"_csrf": "valid-csrf", "calendar_id": "primary", "access_mode": "read_only"}
    resp = await ns["google_calendar_start"](req)
    assert resp.status_code == 403

    # 3. Malformed connection_id -> fail-closed before calling service
    req = _actor_request(allowed_perms={("plannertask", "create")})
    ns["_cloud_form"].return_value = {
        "_csrf": "valid-csrf",
        "connection_id": "not-a-number",
        "calendar_id": "primary",
        "access_mode": "read_only",
    }
    resp = await ns["google_calendar_start"](req)
    assert resp.status_code == 303
    service.connect_google.assert_not_awaited()

    # 4. read_write without write_consent -> rejected fail-closed before calling service
    req = _actor_request(allowed_perms={("plannertask", "create")})
    ns["_cloud_form"].return_value = {"_csrf": "valid-csrf", "calendar_id": "primary", "access_mode": "read_write"}
    resp = await ns["google_calendar_start"](req)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/web/settings?tab=connections#conn-ws-google_calendar"
    service.connect_google.assert_not_awaited()

    # 5. In-place reauth renewal binds connection_id + preserves calendar_id + remembers source return
    req = _actor_request(allowed_perms={("plannertask", "create")}, query_params={"from_sources": "1"})
    ns["_cloud_form"].return_value = {
        "_csrf": "valid-csrf",
        "connection_id": "71",
        "calendar_id": "primary",
        "access_mode": "read_only",
    }
    resp = await ns["google_calendar_start"](req)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("https://accounts.google.com/")
    assert resp.headers["cache-control"] == "no-store"
    sent_payload = service.connect_google.await_args.args[0]
    assert sent_payload.connection_id == 71
    assert sent_payload.calendar_id == "primary"
    assert "gcal-state-1" not in str(req.session)
    assert source_return.consume_source_return(req, "google_calendar", "gcal-state-1") is True
    assert source_return.consume_source_return(req, "google_calendar", "gcal-state-1") is False

    # 6. PlannerConflict (attempting to change calendar_id on renewal) -> explicit error flash
    service.connect_google.side_effect = excs.PlannerConflict("calendar_id_changed")
    resp = await ns["google_calendar_start"](req)
    assert resp.status_code == 303
    assert flashes[-1][0] == "error"
    assert "Нельзя сменить календарь" in flashes[-1][1]


async def test_yandex_discover_select_connect_and_inplace_renewal_never_use_cookie_or_persist_password(monkeypatch):
    _settings_connections._YCAL_DISCOVERY_STORE.clear()
    ns, flashes = _load_settings_route_handlers()
    caldav_items = [{"id": "/calendars/alice@yandex.ru/events-1/", "label": "Рабочий"}]
    service = NS(
        discover_yandex=AsyncMock(return_value={"items": caldav_items}),
        connect_yandex=AsyncMock(return_value={"connection_id": 55, "state": "verified"}),
    )
    excs = _install_fake_calendar_modules(monkeypatch, service)

    secret = "super-secret-caldav-pass"
    req = _actor_request(tenant_id=12, user_id=42, allowed_perms={("plannertask", "create")})
    ns["_cloud_form"].return_value = {
        "_csrf": "valid-csrf",
        "login": "alice@yandex.ru",
        "app_password": secret,
    }
    resp = await ns["yandex_calendar_discover"](req)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/web/settings?tab=connections#conn-ws-yandex_calendar"
    # Discovery MUST stay out of session cookie and NEVER store password
    assert req.session == {}
    assert secret not in str(_settings_connections._YCAL_DISCOVERY_STORE)
    assert secret not in str(flashes)
    discovery = read_yandex_calendar_discovery(12, 42)
    assert discovery == {"login": "alice@yandex.ru", "items": caldav_items}
    assert read_yandex_calendar_discovery(12, 99) == {"login": "", "items": []}

    # Connect with read_write without write_consent -> rejected
    ns["_cloud_form"].return_value = {
        "_csrf": "valid-csrf",
        "login": "alice@yandex.ru",
        "app_password": secret,
        "calendar_id": "/calendars/alice@yandex.ru/events-1/",
        "access_mode": "read_write",
    }
    resp = await ns["yandex_calendar_connect"](req)
    assert resp.status_code == 303
    service.connect_yandex.assert_not_awaited()

    # Connect read_only succeeds and clears server-side discovery for (tenant_id, actor_id)
    ns["_cloud_form"].return_value = {
        "_csrf": "valid-csrf",
        "login": "alice@yandex.ru",
        "app_password": secret,
        "calendar_id": "/calendars/alice@yandex.ru/events-1/",
        "access_mode": "read_only",
    }
    resp = await ns["yandex_calendar_connect"](req)
    assert resp.status_code == 303
    service.connect_yandex.assert_awaited_once()
    assert service.connect_yandex.await_args.args[0].connection_id is None
    assert read_yandex_calendar_discovery(12, 42) == {"login": "", "items": []}
    assert secret not in str(flashes)

    # In-place reauth renewal binds connection_id=55 and preserves immutable calendar_id
    ns["_cloud_form"].return_value = {
        "_csrf": "valid-csrf",
        "connection_id": "55",
        "login": "alice@yandex.ru",
        "app_password": secret,
        "calendar_id": "/calendars/alice@yandex.ru/events-1/",
        "access_mode": "read_only",
    }
    resp = await ns["yandex_calendar_connect"](req)
    assert resp.status_code == 303
    renew_payload = service.connect_yandex.await_args.args[0]
    assert renew_payload.connection_id == 55
    assert renew_payload.calendar_id == "/calendars/alice@yandex.ru/events-1/"
    assert "обновлено" in flashes[-1][1]

    # Malformed connection_id -> fail-closed
    service.connect_yandex.reset_mock()
    ns["_cloud_form"].return_value = {
        "_csrf": "valid-csrf",
        "connection_id": "0",
        "login": "alice@yandex.ru",
        "app_password": secret,
        "calendar_id": "/calendars/alice@yandex.ru/events-1/",
        "access_mode": "read_only",
    }
    resp = await ns["yandex_calendar_connect"](req)
    assert resp.status_code == 303
    service.connect_yandex.assert_not_awaited()

    # PlannerConflict on mismatched calendar_id during renewal -> error flash
    service.connect_yandex.side_effect = excs.PlannerConflict("calendar_id_changed")
    ns["_cloud_form"].return_value = {
        "_csrf": "valid-csrf",
        "connection_id": "55",
        "login": "alice@yandex.ru",
        "app_password": secret,
        "calendar_id": "/calendars/alice@yandex.ru/other/",
        "access_mode": "read_only",
    }
    resp = await ns["yandex_calendar_connect"](req)
    assert resp.status_code == 303
    assert flashes[-1][0] == "error"
    assert "Нельзя сменить календарь" in flashes[-1][1]


async def test_calendar_choose_sync_disconnect_validate_id_csrf_and_perms(monkeypatch):
    ns, _ = _load_settings_route_handlers()
    service = NS(
        choose=AsyncMock(return_value={"selected_connection_id": 10}),
        sync=AsyncMock(return_value={"synced": 2}),
        disconnect=AsyncMock(return_value={"disconnected": True}),
    )
    _install_fake_calendar_modules(monkeypatch, service)

    req = _actor_request(allowed_perms={("plannertask", "update"), ("plannertask", "delete")})
    ns["_cloud_form"].return_value = {"_csrf": "valid-csrf", "provider": "yandex_calendar"}

    assert (await ns["calendar_connection_choose"](req, 0)).status_code == 400
    assert (await ns["calendar_connection_sync"](req, -1)).status_code == 400
    assert (await ns["calendar_connection_disconnect"](req, 0)).status_code == 400

    r1 = await ns["calendar_connection_choose"](req, 10)
    assert r1.status_code == 303 and r1.headers["location"].endswith("#conn-ws-yandex_calendar")
    r2 = await ns["calendar_connection_sync"](req, 10)
    assert r2.status_code == 303 and r2.headers["location"].endswith("#conn-ws-yandex_calendar")
    r3 = await ns["calendar_connection_disconnect"](req, 10)
    assert r3.status_code == 303 and r3.headers["location"].endswith("#conn-ws-yandex_calendar")
    service.choose.assert_awaited_once_with(10)
    service.sync.assert_awaited_once_with(10)
    service.disconnect.assert_awaited_once_with(10)


async def test_slack_mutations_enforce_transactional_authorize_before_lock_and_fail_closed_on_role_downgrade(
    monkeypatch,
):
    ns, flashes = _load_settings_route_handlers()

    row = NS(
        id=91,
        tenant_id=12,
        owner_user_id=42,
        provider_id="slack",
        is_active=True,
        state="verified",
        config={"resources": ["C01OLD"]},
    )
    secret_row = NS(connection_id=91, secret_encrypted="encrypted-slack-token")
    events: list[str] = []

    class ConnectionDenied(Exception):
        pass

    authorize_allowed = {"ok": False}

    async def _fake_authorize(session, tenant_id, actor_id, *, write=False):
        events.append(f"authorize:{tenant_id}:{actor_id}:write={write}")
        if not authorize_allowed["ok"]:
            raise ConnectionDenied("membership_or_role_revoked")

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def begin(self):
            return self

        async def scalar(self, query):
            events.append("scalar_lock")
            return row

        async def get(self, model, pk):
            events.append("get_secret")
            return secret_row if pk == row.id else None

    class _FakeCol:
        def __eq__(self, other):
            return self

        def is_(self, other):
            return self

    class _FakeQuery:
        def where(self, *args):
            return self

        def with_for_update(self):
            events.append("with_for_update")
            return self

    class _FakeWC:
        id = _FakeCol()
        tenant_id = _FakeCol()
        owner_user_id = _FakeCol()
        provider_id = _FakeCol()
        is_active = _FakeCol()

    @contextmanager
    def _tenant_scope(tid):
        events.append(f"tenant_scope:{tid}")
        yield tid

    fake_db = types.ModuleType("app.core.database")
    fake_db.async_session_maker = lambda: _FakeSession()
    fake_perms = types.ModuleType("app.core.permissions")
    fake_perms.set_current_user = lambda user: events.append(f"set_user:{user.id}")
    fake_tc = types.ModuleType("app.core.tenant_context")
    fake_tc.tenant_scope = _tenant_scope
    fake_models = types.ModuleType("app.models")
    fake_models.WorkspaceConnection = _FakeWC
    fake_models.WorkspaceConnectionSecret = object
    fake_mgr = types.ModuleType("app.models.managers.workspace_connection_manager")
    fake_mgr.ConnectionDenied = ConnectionDenied
    fake_mgr._authorize = _fake_authorize
    fake_sa = types.ModuleType("sqlalchemy")
    fake_sa.select = lambda model: _FakeQuery()

    monkeypatch.setitem(sys.modules, "app.core.database", fake_db)
    monkeypatch.setitem(sys.modules, "app.core.permissions", fake_perms)
    monkeypatch.setitem(sys.modules, "app.core.tenant_context", fake_tc)
    monkeypatch.setitem(sys.modules, "app.models", fake_models)
    monkeypatch.setitem(sys.modules, "app.models.managers.workspace_connection_manager", fake_mgr)
    monkeypatch.setitem(sys.modules, "sqlalchemy", fake_sa)

    req = _actor_request(tenant_id=12, user_id=42, personal_access=True)

    # 1. Direct POST after role downgrade / membership loss with valid CSRF -> 403, no lock, no mutation
    ns["_cloud_form"].return_value = {"_csrf": "valid-csrf", "channels": "C01NEW"}
    resp_upd = await ns["slack_connection_update_channels"](req, 91)
    assert resp_upd.status_code == 403
    assert row.config["resources"] == ["C01OLD"]
    assert "with_for_update" not in events
    assert "scalar_lock" not in events

    events.clear()
    ns["_cloud_form"].return_value = {"_csrf": "valid-csrf"}
    resp_disc = await ns["slack_connection_disconnect"](req, 91)
    assert resp_disc.status_code == 403
    assert row.is_active is True
    assert row.state == "verified"
    assert secret_row.secret_encrypted == "encrypted-slack-token"
    assert "with_for_update" not in events
    assert "scalar_lock" not in events

    # 2. Authorized write runs _authorize(..., write=True) BEFORE locking/mutating
    authorize_allowed["ok"] = True
    events.clear()

    # Reject DM channel ID (D...) fail-closed
    ns["_cloud_form"].return_value = {"_csrf": "valid-csrf", "channels": "D01DIRECT"}
    resp = await ns["slack_connection_update_channels"](req, 91)
    assert resp.status_code == 303
    assert row.config["resources"] == ["C01OLD"]
    assert flashes[-1][0] == "error"

    # Accept valid C/G channel IDs (deduplicated + uppercased)
    events.clear()
    ns["_cloud_form"].return_value = {"_csrf": "valid-csrf", "channels": "c01alpha, G02BETA C01ALPHA"}
    resp = await ns["slack_connection_update_channels"](req, 91)
    assert resp.status_code == 303
    assert row.config["resources"] == ["C01ALPHA", "G02BETA"]
    assert events.index("authorize:12:42:write=True") < events.index("with_for_update")
    assert flashes[-1][0] == "success"

    # Disconnect authorizes first, then disables connection and wipes encrypted secret
    events.clear()
    ns["_cloud_form"].return_value = {"_csrf": "valid-csrf"}
    resp = await ns["slack_connection_disconnect"](req, 91)
    assert resp.status_code == 303
    assert events.index("authorize:12:42:write=True") < events.index("with_for_update")
    assert row.is_active is False
    assert row.state == "disabled"
    assert secret_row.secret_encrypted == ""


def _render_task_calendar(*, event_provider, truncated=False):
    def _norm_provider(p):
        out = {
            "items": [],
            "grid_eligible": True,
            "range_complete": True,
            "inventory_only": False,
            "next_before_id": None,
            "limit": 100,
        }
        out.update(p)
        return out

    providers = [
        _norm_provider({"kind": "planner", "status": "available", "pending_truncated": truncated}),
        _norm_provider(event_provider),
    ]
    ctx = settings_context("connections")
    ctx.update(
        year=2026,
        month=6,
        today="2026-06-15",
        prev_year=2026,
        prev_month=5,
        next_year=2026,
        next_month=7,
        scope="mine",
        status_filter="open",
        priority_filter="",
        scope_options=[("mine", "Мои"), ("team", "Команда")],
        status_options=[("open", "Открытые"), ("all", "Все")],
        priority_options=[("", "Любой"), ("high", "Высокий")],
        providers=providers,
        summary={"total": 0, "overdue": 0},
        can_create_task=True,
    )
    return settings_env().get_template("web/task_calendar.html").render(**ctx)


def test_task_calendar_exposes_visible_settings_links_and_honest_inventory_states():
    # 1. Empty / not_configured state without pre-configured providers hides sync prompt
    html_empty = _render_task_calendar(
        event_provider={"kind": "event", "status": "not_configured", "items": [], "grid_eligible": True}
    )
    visible_head = html_empty.split("<section hidden", 1)[0]
    assert "data-calendar-settings-links" not in visible_head
    assert 'data-calendar-event-status="not_configured"' not in visible_head

    # 1b. When a provider IS configured on the server, offer sync only for that provider
    def _render_with_offers(offers):
        ctx = settings_context("connections")
        ctx.update(
            year=2026,
            month=6,
            today="2026-06-15",
            providers=[
                {
                    "kind": "planner",
                    "status": "available",
                    "items": [],
                    "grid_eligible": True,
                    "range_complete": True,
                    "inventory_only": False,
                    "next_before_id": None,
                },
                {
                    "kind": "event",
                    "status": "not_configured",
                    "items": [],
                    "grid_eligible": True,
                    "range_complete": True,
                    "inventory_only": False,
                    "next_before_id": None,
                },
            ],
            calendar_sync_offers=offers,
        )
        return settings_env().get_template("web/task_calendar.html").render(**ctx)

    html_offered = _render_with_offers(
        [
            {
                "provider": "google_calendar",
                "label": "Google Календарь",
                "href": "/web/settings?tab=connections#conn-ws-google_calendar",
            }
        ]
    )
    visible_offered = html_offered.split("<section hidden", 1)[0]
    assert "data-calendar-settings-links" in visible_offered
    assert "/web/settings?tab=connections#conn-ws-google_calendar" in visible_offered
    assert "/web/settings?tab=connections#conn-ws-yandex_calendar" not in visible_offered

    # 2. Unavailable / reauth state
    html_reauth = _render_task_calendar(
        event_provider={"kind": "event", "status": "reauth", "items": [], "grid_eligible": True}
    )
    visible_reauth = html_reauth.split("<section hidden", 1)[0]
    assert 'data-calendar-event-status="reauth"' in visible_reauth
    assert "повторная авторизация" in visible_reauth

    # 3. Populated Yandex CalDAV inventory-only state (grid_eligible=False) + truncated scheduled runs
    html_inventory = _render_task_calendar(
        event_provider={
            "kind": "event",
            "status": "available",
            "grid_eligible": False,
            "inventory_only": True,
            "range_complete": False,
            "next_before_id": 44,
            "items": [
                {
                    "title": "Созвон по релизу",
                    "kind_label": "Событие",
                    "when": "2026-06-16 11:00",
                    "date": "2026-06-16",
                    "time": "11:00",
                    "href": "",
                    "canonical_task_id": None,
                },
                {
                    "title": "Ретро команды",
                    "kind_label": "Событие",
                    "when": "2026-06-18 15:00",
                    "date": "2026-06-18",
                    "time": "15:00",
                    "href": "",
                    "canonical_task_id": None,
                },
            ],
        },
        truncated=True,
    )
    visible_inv = html_inventory.split("<section hidden", 1)[0]
    assert "data-calendar-event-inventory" in visible_inv
    assert "data-calendar-inventory-list" in visible_inv
    assert "Созвон по релизу" in visible_inv
    assert "Ретро команды" in visible_inv
    assert "Яндекс Календаря CalDAV" in visible_inv
    assert "before_event=44" in visible_inv
    assert "data-calendar-run-limit" in visible_inv
    assert "after_agent_id" not in visible_inv


def test_task_calendar_and_google_oauth_callback_wire_sources_return():
    cal_tpl = (ROOT / "app/web/templates/web/task_calendar.html").read_text()
    assert "calendar_sync_offers" in cal_tpl
    assert "data-calendar-settings-links" in cal_tpl
    assert "offer.href" in cal_tpl

    oauth_src = (ROOT / "app/web/settings_oauth.py").read_text()
    assert 'consume_source_return(request, "google_calendar", state)' in oauth_src
    assert 'SOURCES + "google_calendar"' in oauth_src

    js_src = (ROOT / "app/static/js/source-connect.js").read_text()
    assert "formAction" in js_src
