"""P22-T112: Google Calendar, Yandex Calendar (CalDAV), and Slack UI/UX & routes."""

from __future__ import annotations

import ast
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from xml.etree import ElementTree

import pytest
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
YCAL_DISCOVERY_KEY = _settings_connections.YCAL_DISCOVERY_KEY
read_yandex_calendar_discovery = _settings_connections.read_yandex_calendar_discovery
store_yandex_calendar_discovery = _settings_connections.store_yandex_calendar_discovery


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
    ns = {"settings": fake_settings}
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
            # Strip @router.post(...) decorators for direct async invocation.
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
        "_YCAL_DISCOVERY_KEY": YCAL_DISCOVERY_KEY,
        "_store_yandex_calendar_discovery": store_yandex_calendar_discovery,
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


def _actor_request(*, allowed_perms=None, personal_access=True, query_params=None, session=None):
    return NS(
        query_params=query_params or {},
        session={} if session is None else session,
        state=NS(
            tenant_id=12,
            web_user=NS(id=42, is_active=True, username="alice"),
            allowed_perms=set(allowed_perms or set()),
            personal_access=personal_access,
        ),
    )


def _install_fake_calendar_modules(monkeypatch, service_mock):
    from contextlib import contextmanager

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
        OAuthFlowError=OAuthFlowError,
    )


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
    fake_settings.GOOGLE_CALENDAR_CLIENT_SECRET = NS(get_secret_value=lambda: "secret")
    fake_settings.PUBLIC_BASE_URL = "http://localhost"
    assert gcal_ready() is False
    fake_settings.PUBLIC_BASE_URL = "https://assistant.example.test"
    assert gcal_ready() is True

    # Google Calendar requires both permission and configured OAuth to show 'add'
    assert cal_state("google_calendar", [], True, oauth_configured=False) == "unavailable"
    assert cal_state("google_calendar", [], False, oauth_configured=True) == "unavailable"
    assert cal_state("google_calendar", [], True, oauth_configured=True) == "add"
    verified_gcal = [{"provider_id": "google_calendar", "is_active": True, "state": "verified"}]
    assert cal_state("google_calendar", verified_gcal, False, oauth_configured=False) == "connected"
    reauth_gcal = [{"provider_id": "google_calendar", "is_active": True, "state": "reauth"}]
    assert cal_state("google_calendar", reauth_gcal, True, oauth_configured=True) == "renew"
    assert cal_state("google_calendar", reauth_gcal, True, oauth_configured=False) == "unavailable"

    # Yandex Calendar (CalDAV) needs no server OAuth credentials
    assert cal_state("yandex_calendar", [], True) == "add"
    assert cal_state("yandex_calendar", [], False) == "unavailable"
    saved_ycal = [{"provider_id": "yandex_calendar", "is_active": True, "state": "unverified"}]
    assert cal_state("yandex_calendar", saved_ycal, True) == "saved"
    assert cal_state("yandex_calendar", saved_ycal, False) == "unavailable"

    # Slack never claims ready OAuth when oauth_configured=False
    assert sl_state([], True, oauth_configured=False) == "unavailable"
    verified_slack = [{"provider_id": "slack", "is_active": True, "state": "verified"}]
    assert sl_state(verified_slack, False, oauth_configured=False) == "connected"
    unverified_slack = [{"provider_id": "slack", "is_active": True, "state": "unverified"}]
    assert sl_state(unverified_slack, True, oauth_configured=False) == "saved"
    reauth_slack = [{"provider_id": "slack", "is_active": True, "state": "reauth"}]
    assert sl_state(reauth_slack, True, oauth_configured=False) == "unavailable"


def test_settings_connections_renders_calendar_filter_cards_and_honest_states():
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
        calendar_connections=[
            {"id": 71, "provider": "google_calendar", "state": "verified", "calendar_id": "primary", "read_only": True},
            {
                "id": 72,
                "provider": "yandex_calendar",
                "state": "verified",
                "calendar_id": "/calendars/alice@yandex.ru/events/",
                "read_only": False,
            },
        ],
        calendar_selected_connection_id=71,
        calendar_choice_required=False,
        yandex_calendar_discovery={
            "login": "alice@yandex.ru",
            "items": [{"path": "/calendars/alice@yandex.ru/work/", "name": "Работа"}],
        },
        workspace_connection_write=True,
        slack_connections=[
            {
                "id": 91,
                "label": "Slack",
                "state": "verified",
                "is_active": True,
                "hostname": "acme.slack.com",
                "namespace": "T01ACME",
                "scopes": ["channels:read", "channels:history"],
                "resources": ["C01GENERAL", "G02OPS"],
            }
        ],
        slack_transport_enabled=False,
        slack_oauth_configured=False,
    )
    html = settings_env().get_template("web/settings.html").render(**ctx)

    assert 'data-connector-filter="calendar"' in html
    assert "Календари" in html
    assert "icons/providers/google-calendar.svg" in html
    assert "icons/providers/yandex-calendar.svg" in html
    assert "icons/providers/slack.svg" in html

    # Google Calendar start form + connected row actions
    assert 'action="/web/settings/calendar-connections/google/start"' in html
    assert 'action="/web/settings/calendar-connections/71/sync"' in html
    assert 'action="/web/settings/calendar-connections/71/disconnect"' in html
    # Connection 72 is not selected -> shows "Сделать основным"
    assert 'action="/web/settings/calendar-connections/72/choose"' in html

    # Yandex Calendar discovery select + never echoes password
    assert 'formaction="/web/settings/calendar-connections/yandex/discover"' in html
    assert 'value="/calendars/alice@yandex.ru/work/"' in html
    pwd_tag = html.split('name="app_password"', 1)[1].split(">", 1)[0]
    assert "value=" not in pwd_tag

    # Slack existing connection + channel form + honest unconfigured OAuth notice
    assert "acme.slack.com" in html
    assert "T01ACME" in html
    assert 'action="/web/settings/slack-connections/91/channels"' in html
    assert 'value="C01GENERAL, G02OPS"' in html
    assert 'action="/web/settings/slack-connections/91/disconnect"' in html
    assert "пока не настроено на этом сервере" in html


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
    assert "Google Calendar пока не настроен администратором" in html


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
                "slack": "unavailable",
            },
        ),
    )
    assert f'data-source-connect="{platform}"' in sources_html
    assert "Google Календарь" in sources_html
    assert "Яндекс Календарь" in sources_html
    assert "Slack" in sources_html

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
        calendar_connections=[],
        yandex_calendar_discovery={"login": "", "items": []},
        workspace_connection_rows=[],
        workspace_connection_write=True,
        slack_connections=[],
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
    elif platform == "yandex_calendar":
        assert 'formaction="/web/settings/calendar-connections/yandex/discover"' in dialog_html


def test_discovery_session_helper_drops_secrets_and_expires(monkeypatch):
    req = NS(session={})
    store_yandex_calendar_discovery(
        req,
        "alice@yandex.ru",
        [{"path": "/calendars/alice/work/", "name": "Работа", "app_password": "secret-should-not-stick"}],
    )
    assert "secret-should-not-stick" not in str(req.session)
    data = read_yandex_calendar_discovery(req)
    assert data == {"login": "alice@yandex.ru", "items": [{"path": "/calendars/alice/work/", "name": "Работа"}]}

    monkeypatch.setattr(time, "time", lambda: float(req.session[YCAL_DISCOVERY_KEY]["expires"]) + 10)
    assert read_yandex_calendar_discovery(req) == {"login": "", "items": []}
    assert YCAL_DISCOVERY_KEY not in req.session


async def test_google_calendar_start_route_checks_csrf_perms_consent_and_source_return(monkeypatch):
    ns, flashes = _load_settings_route_handlers()
    service = NS(
        connect_google=AsyncMock(
            return_value={"authorize_url": "https://accounts.google.com/o/oauth2/v2/auth?state=gcal-state-1"}
        )
    )
    _install_fake_calendar_modules(monkeypatch, service)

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

    # 3. read_write without write_consent -> rejected fail-closed before calling service
    req = _actor_request(allowed_perms={("plannertask", "create")})
    ns["_cloud_form"].return_value = {"_csrf": "valid-csrf", "calendar_id": "primary", "access_mode": "read_write"}
    resp = await ns["google_calendar_start"](req)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/web/settings?tab=connections#conn-ws-google_calendar"
    service.connect_google.assert_not_awaited()

    # 4. Valid start from Sources remembers provider-scoped return hint
    req = _actor_request(allowed_perms={("plannertask", "create")}, query_params={"from_sources": "1"})
    ns["_cloud_form"].return_value = {
        "_csrf": "valid-csrf",
        "calendar_id": "primary",
        "access_mode": "read_only",
    }
    resp = await ns["google_calendar_start"](req)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("https://accounts.google.com/")
    assert resp.headers["cache-control"] == "no-store"
    assert "gcal-state-1" not in str(req.session)
    assert source_return.consume_source_return(req, "google_calendar", "gcal-state-1") is True
    assert source_return.consume_source_return(req, "google_calendar", "gcal-state-1") is False


async def test_yandex_discover_and_connect_never_persist_password(monkeypatch):
    ns, flashes = _load_settings_route_handlers()
    service = NS(
        discover_yandex=AsyncMock(return_value={"items": [{"path": "/calendars/alice/work/", "name": "Работа"}]}),
        connect_yandex=AsyncMock(return_value={"connection_id": 55, "state": "verified"}),
    )
    _install_fake_calendar_modules(monkeypatch, service)

    secret = "super-secret-caldav-pass"
    req = _actor_request(allowed_perms={("plannertask", "create")})
    ns["_cloud_form"].return_value = {
        "_csrf": "valid-csrf",
        "login": "alice@yandex.ru",
        "app_password": secret,
    }
    resp = await ns["yandex_calendar_discover"](req)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/web/settings?tab=connections#conn-ws-yandex_calendar"
    assert secret not in str(req.session)
    assert secret not in str(flashes)
    assert read_yandex_calendar_discovery(req)["items"] == [{"path": "/calendars/alice/work/", "name": "Работа"}]

    # Connect with read_write without write_consent -> rejected
    ns["_cloud_form"].return_value = {
        "_csrf": "valid-csrf",
        "login": "alice@yandex.ru",
        "app_password": secret,
        "calendar_id": "/calendars/alice/work/",
        "access_mode": "read_write",
    }
    resp = await ns["yandex_calendar_connect"](req)
    assert resp.status_code == 303
    service.connect_yandex.assert_not_awaited()

    # Connect read_only succeeds and clears session discovery
    ns["_cloud_form"].return_value = {
        "_csrf": "valid-csrf",
        "login": "alice@yandex.ru",
        "app_password": secret,
        "calendar_id": "/calendars/alice/work/",
        "access_mode": "read_only",
    }
    resp = await ns["yandex_calendar_connect"](req)
    assert resp.status_code == 303
    service.connect_yandex.assert_awaited_once()
    assert YCAL_DISCOVERY_KEY not in req.session
    assert secret not in str(flashes)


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

    # Non-positive ID rejected with 400
    assert (await ns["calendar_connection_choose"](req, 0)).status_code == 400
    assert (await ns["calendar_connection_sync"](req, -1)).status_code == 400
    assert (await ns["calendar_connection_disconnect"](req, 0)).status_code == 400

    # Valid calls route to service and redirect to matching anchor
    r1 = await ns["calendar_connection_choose"](req, 10)
    assert r1.status_code == 303 and r1.headers["location"].endswith("#conn-ws-yandex_calendar")
    r2 = await ns["calendar_connection_sync"](req, 10)
    assert r2.status_code == 303 and r2.headers["location"].endswith("#conn-ws-yandex_calendar")
    r3 = await ns["calendar_connection_disconnect"](req, 10)
    assert r3.status_code == 303 and r3.headers["location"].endswith("#conn-ws-yandex_calendar")
    service.choose.assert_awaited_once_with(10)
    service.sync.assert_awaited_once_with(10)
    service.disconnect.assert_awaited_once_with(10)


async def test_slack_channels_validation_and_disconnect_clear_secret(monkeypatch):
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

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def begin(self):
            return self

        async def scalar(self, query):
            return row

        async def get(self, model, pk):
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
            return self

    class _FakeWC:
        id = _FakeCol()
        tenant_id = _FakeCol()
        owner_user_id = _FakeCol()
        provider_id = _FakeCol()
        is_active = _FakeCol()

    fake_db = types.ModuleType("app.core.database")
    fake_db.async_session_maker = lambda: _FakeSession()
    fake_models = types.ModuleType("app.models")
    fake_models.WorkspaceConnection = _FakeWC
    fake_models.WorkspaceConnectionSecret = object
    fake_sa = types.ModuleType("sqlalchemy")
    fake_sa.select = lambda model: _FakeQuery()
    monkeypatch.setitem(sys.modules, "app.core.database", fake_db)
    monkeypatch.setitem(sys.modules, "app.models", fake_models)
    monkeypatch.setitem(sys.modules, "sqlalchemy", fake_sa)

    req = _actor_request(personal_access=True)

    # Reject DM channel ID (D...) fail-closed
    ns["_cloud_form"].return_value = {"_csrf": "valid-csrf", "channels": "D01DIRECT"}
    resp = await ns["slack_connection_update_channels"](req, 91)
    assert resp.status_code == 303
    assert row.config["resources"] == ["C01OLD"]
    assert flashes[-1][0] == "error"

    # Accept valid C/G channel IDs (deduplicated + uppercased)
    ns["_cloud_form"].return_value = {"_csrf": "valid-csrf", "channels": "c01alpha, G02BETA C01ALPHA"}
    resp = await ns["slack_connection_update_channels"](req, 91)
    assert resp.status_code == 303
    assert row.config["resources"] == ["C01ALPHA", "G02BETA"]
    assert flashes[-1][0] == "success"

    # Disconnect disables connection and wipes encrypted secret
    ns["_cloud_form"].return_value = {"_csrf": "valid-csrf"}
    resp = await ns["slack_connection_disconnect"](req, 91)
    assert resp.status_code == 303
    assert row.is_active is False
    assert row.state == "disabled"
    assert secret_row.secret_encrypted == ""


def test_task_calendar_and_google_oauth_callback_wire_sources_return():
    cal_tpl = (ROOT / "app/web/templates/web/task_calendar.html").read_text()
    assert "/web/settings?tab=connections#conn-ws-google_calendar" in cal_tpl

    oauth_src = (ROOT / "app/web/settings_oauth.py").read_text()
    assert 'consume_source_return(request, "google_calendar", state)' in oauth_src
    assert 'SOURCES + "google_calendar"' in oauth_src

    js_src = (ROOT / "app/static/js/source-connect.js").read_text()
    assert "formAction" in js_src
