"""Offline Yandex Calendar consent, targeted renewal and refresh at the provider and SQL boundaries."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet

from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.calendar.transport import CalendarTransport
from app.integrations.calendar.yandex_api import CREATE_SCOPE
from app.integrations.oauth.service import decode_secret_bundle, encode_secret_bundle
from app.models import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.calendar import CalendarChoice
from app.services.calendar import yandex_picker
from app.services.connections import provider_oauth as oauth
from tests.unit_web.test_p23_t34_yandex_connect import visible_calendar_providers

pytestmark = pytest.mark.asyncio
BINDING = dict(tenant_id=6, actor_id=9, session_id="test-browser")
WORK = "019eb15f-5bb9-7a98-b605-e9a81961f7c4"
HOME = "11111111-2222-3333-4444-555555555555"
NOW = datetime(2026, 12, 1, tzinfo=UTC)
WRITE = ("read_write", "")
READ = ("read_only", "")


class Boundary:
    """A single web owner and one optional existing REST connection."""

    def __init__(self):
        self.row = None
        self.secret = None
        self.calls = []
        self.scopes = {}
        self.items = [
            {"calendar_id": HOME, "name": "Shared", "capabilities": {"can_create_events": False}},
            {"calendar_id": WORK, "name": "Work", "capabilities": {"can_create_events": True}},
        ]

    def existing(self):
        self.row = WorkspaceConnection(
            id=72,
            tenant_id=6,
            owner_user_id=9,
            is_active=True,
            provider_id="yandex_calendar",
            auth_method="oauth2",
            state="verified",
            label="Previous",
            config={"calendar_id": WORK, "calendar_api": "rest", "read_only": True, "write_consent": False},
        )
        self.secret = WorkspaceConnectionSecret(connection_id=72, secret_encrypted="previous-ciphertext")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def begin(self):
        return self

    async def scalars(self, statement):
        return await visible_calendar_providers(statement, BINDING["actor_id"])

    async def scalar(self, stmt):
        table = stmt.get_final_froms()[0].name
        params = stmt.compile().params
        if table == "users":
            assert params["id_1"] == 9
            return 9
        if table == "tenants":
            assert params["id_1"] == 6
            return 6
        if table == "tenant_users":
            assert (params["user_id_1"], params["tenant_id_1"], params["channel_1"]) == (9, 6, "web")
            return SimpleNamespace(role_id=1)
        if table == "workspace_roles":
            return "owner"
        assert (params["tenant_id_1"], params["owner_user_id_1"]) == (6, 9)
        if table == "calendar_choices":
            return CalendarChoice(tenant_id=6, owner_user_id=9, connection_id=72)
        assert table == "workspace_connections" and params["provider_id_1"] == "yandex_calendar"
        if self.row is not None:
            assert params["id_1"] == 72 and params["auth_method_1"] == "oauth2"
        return self.row

    async def get(self, cls, key):
        assert cls == WorkspaceConnectionSecret and key == 72
        return self.secret

    def add(self, row):
        if isinstance(row, WorkspaceConnection):
            assert self.row is None
            self.row = row
        else:
            assert isinstance(row, WorkspaceConnectionSecret) and self.secret is None
            self.secret = row

    async def flush(self):
        self.row.id = 72

    async def exchange(self, url, *, data, **kwargs):
        assert url == "https://oauth.yandex.ru/token"
        assert data["client_id"] == "fixture-calendar" and data["client_secret"] == "fixture-secret"
        self.calls.append(data["grant_type"])
        if data["grant_type"] == "refresh_token":
            assert data["refresh_token"] == "refresh"
        else:
            assert data["code"] == "fixture-code" and data["code_verifier"]
        return 200, {"access_token": "new-grant", "refresh_token": "refresh", "expires_in": 7200, **self.scopes}


@pytest.fixture
def boundary(monkeypatch):
    env = Boundary()
    monkeypatch.setattr(oauth.settings, "CALENDAR_EVENT_WRITE_ENABLED", True)
    monkeypatch.setattr(oauth.settings, "PUBLIC_BASE_URL", "https://app.example.test")
    monkeypatch.setattr(oauth.settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    for kind in ("AUTH", "DISK", "DISK_WRITE", "MAIL", "CALENDAR"):
        monkeypatch.setattr(oauth.settings, f"YANDEX_{kind}_CLIENT_ID", f"fixture-{kind.lower()}")
    monkeypatch.setattr(oauth.settings, "YANDEX_CALENDAR_CLIENT_SECRET", "fixture-secret")
    monkeypatch.setattr(oauth, "async_session_maker", lambda: env)
    monkeypatch.setattr(oauth, "post_oauth_form", env.exchange)

    async def discover(self, method, url, *, headers, params):
        assert (method, url) == ("GET", "https://cloud-api.yandex.net/v1/calendar/user-calendars")
        assert params == {"limit": 100} and headers["Authorization"] == "OAuth new-grant"
        env.calls.append("discover")
        return httpx.Response(200, json={"items": env.items})

    monkeypatch.setattr(CalendarTransport, "request", discover)
    with tenant_scope(6), permission_scope(SimpleNamespace(id=9, is_active=True)):
        yield env


async def start(setup, connection_id=None):
    url = await oauth.start_provider_oauth(
        **BINDING, provider_id="yandex_calendar", setup=setup, connection_id=connection_id
    )
    query = parse_qs(urlsplit(url).query)
    assert query["scope"] == [CREATE_SCOPE if setup == WRITE else oauth.YANDEX_CALENDAR_SCOPE]
    assert query["force_confirm"] == ["yes"] and WORK not in url
    return query["state"][0]


async def complete(state):
    return await oauth.complete_yandex_calendar_oauth(**BINDING, state=state, code="fixture-code", cancelled=False)


async def test_write_requires_explicit_picker_even_when_only_one_calendar_is_writable(boundary):
    result = await complete(await start(WRITE))
    handle = result["picker"]
    try:
        assert result["labels"] == ["Work"] and result["write_consent"] is True
        assert boundary.row is None and boundary.secret is None
        grant = yandex_picker.consume(handle, **BINDING)
        assert grant.write_consent is True and grant.calendars == ((WORK, "Work"),)
        assert await oauth.save_yandex_calendar(grant, 0) == {
            "connection_id": 72,
            "calendar_id": WORK,
            "state": "verified",
        }
    finally:
        yandex_picker.discard(handle)
    assert boundary.calls == ["authorization_code", "discover"]
    assert boundary.row.config == {
        "calendar_api": "rest",
        "calendar_id": WORK,
        "consented_by": 9,
        "read_only": False,
        "write_consent": True,
    }
    assert boundary.row.label == "Work"
    assert decode_secret_bundle(boundary.secret.secret_encrypted)["scope"] == CREATE_SCOPE


async def test_targeted_upgrade_and_read_only_renewal_replace_only_the_bound_grant(boundary):
    boundary.existing()
    boundary.items[0]["capabilities"]["can_create_events"] = True
    boundary.scopes["scope"] = " ".join(reversed(CREATE_SCOPE.split()))
    state = await start(WRITE, 72)
    assert boundary.row.config["read_only"] and boundary.secret.secret_encrypted == "previous-ciphertext"
    result = await complete(state)
    assert result["calendar_id"] == WORK and result["connection_id"] == 72
    assert boundary.row.config["write_consent"] is True and boundary.row.label == "Work"
    assert decode_secret_bundle(boundary.secret.secret_encrypted)["scope"] == CREATE_SCOPE
    with pytest.raises(oauth.ProviderOAuthError, match="invalid_state"):
        await complete(state)
    boundary.scopes.clear()
    assert await complete(await start(READ, 72)) == result
    assert boundary.row.config["read_only"] is True and boundary.row.config["write_consent"] is False
    assert decode_secret_bundle(boundary.secret.secret_encrypted)["scope"] == oauth.YANDEX_CALENDAR_SCOPE


@pytest.mark.parametrize(
    "setup,scope",
    [
        (READ, CREATE_SCOPE),
        (WRITE, oauth.YANDEX_CALENDAR_SCOPE),
        (WRITE, CREATE_SCOPE + " calendar:write_all"),
        (WRITE, None),
    ],
)
async def test_mismatched_callback_scope_is_rejected_before_discovery(boundary, setup, scope):
    boundary.existing()
    boundary.scopes["scope"] = scope
    with pytest.raises(oauth.ProviderOAuthError, match="unexpected_scope"):
        await complete(await start(setup, 72))
    assert boundary.calls == ["authorization_code"] and boundary.secret.secret_encrypted == "previous-ciphertext"


@pytest.mark.parametrize("capability", [False, 1, None])
async def test_write_cannot_fall_back_to_another_calendar_on_lost_capability(boundary, capability):
    boundary.existing()
    boundary.items[0]["capabilities"]["can_create_events"] = True
    boundary.items[1]["capabilities"] = {} if capability is None else {"can_create_events": capability}
    with pytest.raises(oauth.ProviderOAuthError, match="calendar_not_writable"):
        await complete(await start(WRITE, 72))
    assert boundary.row.config["read_only"] and boundary.secret.secret_encrypted == "previous-ciphertext"


async def test_changed_target_or_caldav_path_never_receives_a_write_grant(boundary):
    boundary.existing()
    state = await start(WRITE, 72)
    boundary.row.config["calendar_id"] = HOME
    with pytest.raises(oauth.ProviderOAuthError, match="connection_denied"):
        await complete(state)
    boundary.row.config["calendar_id"] = "/calendars/fixture/work/"
    with pytest.raises(oauth.ProviderOAuthError, match="calendar_reselect"):
        await start(WRITE, 72)
    assert not boundary.calls and boundary.secret.secret_encrypted == "previous-ciphertext"


@pytest.mark.parametrize(
    "case", ["ok", "omitted", "narrow", "broad", "read_token", "other_owner", "client_changed", "revoked"]
)
async def test_calendar_refresh_cannot_upgrade_or_lose_consent(boundary, case):
    boundary.existing()
    row = boundary.row
    row.config.update(read_only=False, write_consent=True, consented_by=9)
    if case == "other_owner":
        row.config["consented_by"] = 10
    if case == "revoked":
        row.config["write_consent"] = False
    invalid = case in {"read_token", "other_owner", "client_changed", "revoked"}
    original = encode_secret_bundle(
        access_token="previous-grant",
        refresh_token="refresh",
        scope=oauth.YANDEX_CALENDAR_SCOPE if case == "read_token" else CREATE_SCOPE,
        client_id="previous-client" if case == "client_changed" else "fixture-calendar",
        expires_at=NOW + timedelta(seconds=7200 if invalid else 1),
    )
    boundary.secret.secret_encrypted = original
    if case != "omitted":
        boundary.scopes["scope"] = {"narrow": oauth.YANDEX_CALENDAR_SCOPE, "broad": CREATE_SCOPE + " mail:imap_ro"}.get(
            case, CREATE_SCOPE
        )
    if case in {"ok", "omitted"}:
        assert await oauth.resolve_oauth_access_token(boundary, row, now=NOW) == "new-grant"
        assert decode_secret_bundle(boundary.secret.secret_encrypted)["scope"] == CREATE_SCOPE
    else:
        with pytest.raises(oauth.ProviderOAuthError, match="reauth_required"):
            await oauth.resolve_oauth_access_token(boundary, row, now=NOW)
        assert row.state == "reauth" and boundary.secret.secret_encrypted == original
    assert boundary.calls == ([] if invalid else ["refresh_token"])


async def test_existing_caldav_token_remains_separate_from_rest_grant_validation(boundary):
    boundary.existing()
    boundary.row.config = {"calendar_id": "/calendars/fixture/work/", "read_only": True}
    boundary.secret.secret_encrypted = encode_secret_bundle(
        access_token="legacy-access",
        refresh_token=None,
        scope="login:info calendar:all",
        expires_at=NOW + timedelta(hours=1),
    )
    assert await oauth.resolve_oauth_access_token(boundary, boundary.row, now=NOW) == "legacy-access"
    with pytest.raises(oauth.ProviderOAuthError, match="reauth_required"):
        oauth.validate_yandex_calendar_grant(boundary.row, decode_secret_bundle(boundary.secret.secret_encrypted))
    assert not boundary.calls


@pytest.mark.parametrize("step", ["start", "callback", "pick"])
async def test_runtime_kill_blocks_pending_write_grants(boundary, monkeypatch, step):
    from app.services.commands.ledger import RUNTIME_KILL_SWITCHES

    if step != "start":
        state = await start(WRITE)
    if step == "pick":
        result = await complete(state)
        grant = yandex_picker.consume(result["picker"], **BINDING)
    monkeypatch.setitem(RUNTIME_KILL_SWITCHES, "calendar.event_write.v1", True)
    with pytest.raises(oauth.ProviderOAuthError, match="calendar_write_disabled"):
        if step == "start":
            await start(WRITE)
        elif step == "callback":
            await complete(state)
        else:
            await oauth.save_yandex_calendar(grant, 0)
    assert boundary.row is None and boundary.secret is None
    assert boundary.calls == (["authorization_code", "discover"] if step == "pick" else [])
