"""Offline OAuth boundaries. All client values, actors, URLs and tokens are synthetic."""

import socket
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import make_transient_to_detached

from app.integrations.oauth.service import decode_secret_bundle, encode_secret_bundle
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.services.connections import provider_oauth as oauth

PROVIDERS = ("yandex_mail", "yandex_calendar")
NOW = datetime(2026, 12, 1, tzinfo=UTC)


async def _visible_providers(statement):
    assert statement.get_final_froms()[0].name == "connector_providers"
    assert [column.key for column in statement.selected_columns] == ["provider_id"]
    params = statement.compile().params
    assert (params["id_1"], params["codename_1"]) == (9, "superuser")
    return PROVIDERS


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(oauth.settings, "PUBLIC_BASE_URL", "https://app.example.test")
    monkeypatch.setattr(oauth.settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    for kind in ("AUTH", "DISK", "DISK_WRITE", "MAIL", "CALENDAR"):
        monkeypatch.setattr(oauth.settings, f"YANDEX_{kind}_CLIENT_ID", f"fixture-{kind.lower()}")
        monkeypatch.setattr(oauth.settings, f"YANDEX_{kind}_CLIENT_SECRET", f"fixture-secret-{kind.lower()}")
    return monkeypatch


def dns_boundary(host, port):
    assert (host, port) == ("oauth.yandex.ru", 443)
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("collision", ["AUTH", "DISK", "DISK_WRITE", "SIBLING", "MISSING_ID", "MISSING_SECRET"])
async def test_incomplete_or_cross_registered_client_has_no_offer_start_or_exchange(configured, provider, collision):
    # Reserve even a partially configured sibling/foreign registration, including equivalent hex ID casing.
    kind = provider.removeprefix("yandex_").upper()
    sibling = "CALENDAR" if kind == "MAIL" else "MAIL"
    if collision.startswith("MISSING_"):
        configured.setattr(oauth.settings, f"YANDEX_{kind}_CLIENT_{collision[8:]}", " \t ")
    else:
        foreign = sibling if collision == "SIBLING" else collision
        configured.setattr(oauth.settings, f"YANDEX_{foreign}_CLIENT_SECRET", "")
        configured.setattr(oauth.settings, f"YANDEX_{kind}_CLIENT_ID", f"  FIXTURE-{foreign}  ")
    assert not oauth.provider_oauth_configured(provider)
    with pytest.raises(oauth.ProviderOAuthError, match="not_configured"):
        await oauth.start_provider_oauth(provider_id=provider, tenant_id=1, actor_id=2, session_id="test-session")
    spec = oauth.SPECS[provider]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: pytest.fail("unexpected token request"))
    ) as client:
        with pytest.raises(oauth.ProviderOAuthError, match="not_configured"):
            await oauth._exchange_code(
                spec,
                code="fixture-code",
                redirect_uri="https://app.example.test" + spec.callback_path,
                code_verifier="fixture-verifier",
                http_client=client,
                resolver=dns_boundary,
            )


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_only_provider_registration_is_used_at_token_endpoint(configured, provider):
    kind = provider.removeprefix("yandex_")
    sibling = "CALENDAR" if kind == "mail" else "MAIL"
    configured.setattr(oauth.settings, f"YANDEX_{sibling}_CLIENT_ID", "")
    assert oauth.provider_oauth_configured(provider)
    assert not oauth.provider_oauth_configured(f"yandex_{sibling.lower()}")
    spec = oauth.SPECS[provider]
    callback = (
        "https://app.example.test"
        + {
            "mail": "/web/settings/mail-connections/yandex_mail/oauth/callback",
            "calendar": "/web/settings/calendar-connections/yandex/oauth/callback",
        }[kind]
    )
    assert "https://app.example.test" + spec.callback_path == callback
    requests = []

    def receive(req):
        assert str(req.url) == "https://oauth.yandex.ru/token"
        requests.append(parse_qs(req.content.decode()))
        return httpx.Response(200, json={"access_token": "synthetic-access"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        result = await oauth._exchange_code(
            spec,
            code="fixture-code",
            redirect_uri=callback,
            code_verifier="fixture-verifier",
            http_client=client,
            resolver=dns_boundary,
            expected_client_id=f"fixture-{kind}",
        )
    assert result["access_token"] == "synthetic-access"
    assert requests == [
        dict(
            grant_type=["authorization_code"],
            client_id=[f"fixture-{kind}"],
            client_secret=[f"fixture-secret-{kind}"],
            redirect_uri=[callback],
            code_verifier=["fixture-verifier"],
            code=["fixture-code"],
        )
    ]


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    "scenario", ["bound", "changed_client", "unbound", "unbound_unexpired", "collision", "broader_grant"]
)
async def test_existing_account_refresh_uses_issuing_client_or_requests_reconnect(configured, provider, scenario):
    kind = provider.removeprefix("yandex_")
    cid = f"fixture-{kind}"
    ttl = 600 if scenario == "unbound_unexpired" else 10
    bundle = dict(
        access_token="previous-access",
        refresh_token="previous-refresh",
        scope=oauth.SPECS[provider].scope,
        expires_at=NOW + timedelta(seconds=ttl),
    )
    if not scenario.startswith("unbound"):
        bundle["client_id"] = "previous-client" if scenario == "changed_client" else cid
    if scenario == "collision":
        configured.setattr(oauth.settings, "YANDEX_DISK_WRITE_CLIENT_ID", cid)
    ciphertext = encode_secret_bundle(**bundle)
    row = WorkspaceConnectionSecret(connection_id=7, secret_encrypted=ciphertext)
    conn = WorkspaceConnection(id=7, owner_user_id=9, provider_id=provider, state="verified", is_active=True)
    make_transient_to_detached(row)
    calls = []

    def receive(req):
        calls.append(parse_qs(req.content.decode()))
        return httpx.Response(
            200,
            json={
                "access_token": "renewed-access",
                "refresh_token": "renewed-refresh",
                "expires_in": 7200,
                **({"scope": "calendar:all mail:smtp"} if scenario == "broader_grant" else {}),
            },
        )

    # Identity-map hit on an UNBOUND session. No engine, transaction on a database, or SQL possible.
    async with AsyncSession() as session, httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        configured.setattr(session, "scalars", _visible_providers)
        session.add(row)
        if scenario in {"changed_client", "unbound", "collision", "broader_grant"}:
            with pytest.raises(oauth.ProviderOAuthError, match="reauth_required"):
                await oauth.resolve_oauth_access_token(
                    session, conn, http_client=client, resolver=dns_boundary, now=NOW
                )
            assert conn.state == "reauth" and conn.is_active and row.secret_encrypted == ciphertext
            assert len(calls) == (1 if scenario == "broader_grant" else 0)
        else:
            token = await oauth.resolve_oauth_access_token(
                session, conn, http_client=client, resolver=dns_boundary, now=NOW
            )
            if scenario == "unbound_unexpired":
                assert token == "previous-access" and not calls and row.secret_encrypted == ciphertext
            else:
                assert token == "renewed-access" and decode_secret_bundle(row.secret_encrypted)["client_id"] == cid
                assert calls == [
                    dict(
                        grant_type=["refresh_token"],
                        client_id=[cid],
                        client_secret=[f"fixture-secret-{kind}"],
                        refresh_token=["previous-refresh"],
                    )
                ]


@pytest.mark.parametrize(
    ("provider", "scopes"),
    [
        ("yandex_mail", {"login:email", "mail:imap_ro"}),
        ("yandex_calendar", {"calendar:calendars.read", "calendar:events.read"}),
    ],
)
async def test_scopes_and_pending_registration_cannot_change_in_flight(configured, provider, scopes):
    spec = oauth.SPECS[provider]
    assert set(spec.scope.split()) == scopes
    assert oauth._yandex_granted_scope({}, spec.scope) == spec.scope
    assert oauth._yandex_granted_scope({"scope": " ".join(reversed(sorted(scopes)))}, spec.scope) == spec.scope
    for invalid in [None, "", 7, "login:info", spec.scope + " calendar:all"]:
        with pytest.raises(oauth.ProviderOAuthError, match="unexpected_scope"):
            oauth._yandex_granted_scope({"scope": invalid}, spec.scope)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: pytest.fail("unexpected HTTP"))) as client:
        with pytest.raises(oauth.ProviderOAuthError, match="invalid_state"):
            await oauth._exchange_code(
                spec,
                code="test-code",
                redirect_uri="https://app.example.test" + spec.callback_path,
                code_verifier="test-verifier",
                expected_client_id="superseded-registration",
                http_client=client,
                resolver=dns_boundary,
            )


@pytest.mark.parametrize("setup", [("read_write", "on"), ("read_only", "on")])
async def test_calendar_write_setup_fails_before_authorization(configured, setup):
    with pytest.raises(oauth.ProviderOAuthError, match="read_only_required"):
        await oauth.start_provider_oauth(
            provider_id="yandex_calendar", tenant_id=1, actor_id=2, session_id="test-session", setup=setup
        )


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_cancelled_callback_consumes_actor_bound_state_without_http_or_database(configured, provider):
    spec = oauth.SPECS[provider]
    pending = oauth.oauth_state_store.issue(
        tenant_id=6,
        actor_user_id=9,
        provider_id=provider,
        connection_id=None,
        redirect_uri="https://app.example.test" + spec.callback_path,
        browser_session_id="test-session",
        setup=("read_only", ""),
        client_id="fixture-" + provider.removeprefix("yandex_"),
    )
    args = dict(
        tenant_id=6, actor_id=9, session_id="test-session", state=pending.state_token, code=None, cancelled=True
    )
    if provider == "yandex_mail":
        args["provider_id"] = provider
        complete = oauth.complete_mail_oauth
    else:
        complete = oauth.complete_yandex_calendar_oauth
    with pytest.raises(oauth.ProviderOAuthError, match="cancelled"):
        await complete(**args)
    with pytest.raises(oauth.ProviderOAuthError, match="invalid_state"):
        await complete(**args)


async def test_yandex_mail_identity_cannot_be_guessed_from_login(configured):
    def resolve(host, port):
        assert (host, port) == ("login.yandex.ru", 443)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"login": "shortlogin"}))
    ) as client:
        with pytest.raises(oauth.ProviderOAuthError, match="email_unavailable"):
            await oauth._resolve_mail_identity(
                oauth.SPECS["yandex_mail"], "unit-only-access", http_client=client, resolver=resolve
            )


class _Result:
    def __init__(self, obj):
        self.obj = obj

    def scalar_one_or_none(self):
        return self.obj


class _DatabaseBoundary:
    """External database witness; actual SQL expression predicates select synthetic rows."""

    def __init__(self, row, secret):
        self.row = row
        self.secret = secret
        self.role = "owner"
        self.web_member = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    def begin(self):
        return self

    async def scalars(self, stmt):
        return await _visible_providers(stmt)

    async def execute(self, stmt):
        return _Result(await self.scalar(stmt))

    async def scalar(self, stmt):
        from types import SimpleNamespace

        from sqlalchemy.sql import operators

        table = stmt.get_final_froms()[0].name
        params = stmt.compile().params
        if table == "users":
            return 9 if params["id_1"] == 9 else None
        if table == "tenants":
            return 6 if params["id_1"] == 6 else None
        if table == "tenant_users":
            # A non-web membership remains authorized when the web membership is revoked.
            if params.get("channel_1") == "web" and not self.web_member:
                return None
            return SimpleNamespace(role_id=1) if (params["tenant_id_1"], params["user_id_1"]) == (6, 9) else None
        if table == "workspace_roles":
            return self.role
        if table == "calendar_choices":
            return SimpleNamespace(connection_id=self.row.id)
        assert table == "workspace_connections", table
        for condition in stmt._where_criteria:
            value = getattr(self.row, condition.left.key)
            if condition.operator == operators.eq and value != condition.right.value:
                return None
            if condition.operator == operators.is_ and not value:
                return None
            if condition.operator == operators.in_op and value not in condition.right.value:
                return None
        return self.row

    async def get(self, cls, pk):
        assert cls is WorkspaceConnectionSecret and pk == self.row.id
        return self.secret

    def add(self, row):
        pytest.fail("Existing targeted reconnect must not create a row or replace its binding")


@pytest.fixture
def actor_scope(configured):
    from types import SimpleNamespace

    from app.core.permissions import set_current_user
    from app.core.tenant_context import tenant_scope

    set_current_user(SimpleNamespace(id=9, is_active=True))
    try:
        with tenant_scope(6):
            yield
    finally:
        set_current_user(None)


@pytest.mark.parametrize(
    "case", ["same_account", "different_account", "imap_rejected", "disabled", "different_owner", "role_revoked"]
)
async def test_targeted_mail_login_never_rebinds_existing_account(configured, actor_scope, case):
    from urllib.parse import urlsplit

    from app.integrations.mail_check import CheckResult

    row = WorkspaceConnection(
        id=72,
        tenant_id=6,
        owner_user_id=9,
        provider_id="yandex_mail",
        auth_method="oauth2",
        label="Custom label",
        account_key="old@example.test",
        config={"account_login": "old@example.test"},
        state="reauth",
        is_active=True,
    )
    secret = WorkspaceConnectionSecret(connection_id=72, secret_encrypted="old ciphertext")
    db = _DatabaseBoundary(row, secret)
    configured.setattr(oauth, "async_session_maker", lambda: db)
    if case == "different_owner":
        row.owner_user_id = 10
        with pytest.raises(oauth.ProviderOAuthError, match="connection_denied"):
            await oauth.start_provider_oauth(
                provider_id="yandex_mail", tenant_id=6, actor_id=9, session_id="session", connection_id=72
            )
        assert secret.secret_encrypted == "old ciphertext"
        return
    start = await oauth.start_provider_oauth(
        provider_id="yandex_mail", tenant_id=6, actor_id=9, session_id="session", connection_id=72
    )
    state = parse_qs(urlsplit(start).query)["state"][0]
    if case == "disabled":
        row.is_active = False
    if case == "role_revoked":
        db.role = "viewer"
    hits = []

    def transport(req):
        hits.append(req.url.host)
        if req.url.host == "oauth.yandex.ru":
            return httpx.Response(200, json={"access_token": "new-synthetic-access"})
        assert req.url.host == "login.yandex.ru"
        return httpx.Response(
            200, json={"default_email": "other@example.test" if case == "different_account" else "old@example.test"}
        )

    def dns(host, port):
        assert host in {"oauth.yandex.ru", "login.yandex.ru"} and port == 443
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    def mail_check(provider, email, token, _password, method):
        assert provider == "yandex_mail" and email == row.account_key and method == "oauth2"
        hits.append("imap")
        return CheckResult("reauth", "secret_unavailable") if case == "imap_rejected" else CheckResult("verified", "ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        call = oauth.complete_mail_oauth(
            provider_id="yandex_mail",
            tenant_id=6,
            actor_id=9,
            session_id="session",
            state=state,
            code="synthetic-code",
            cancelled=False,
            http_client=client,
            resolver=dns,
            mail_checker=mail_check,
        )
        if case == "same_account":
            result = await call
            assert result["connection_id"] == 72 and result["state"] == "verified"
            assert row.label == "Custom label" and row.is_active and row.owner_user_id == 9
            assert decode_secret_bundle(secret.secret_encrypted)["access_token"] == "new-synthetic-access"
            assert row.config["send_enabled"] is False
        elif case == "role_revoked":
            from app.models.managers.workspace_connection_manager import ConnectionDenied

            with pytest.raises(ConnectionDenied):
                await call
            assert not hits and secret.secret_encrypted == "old ciphertext" and row.state == "reauth"
        else:
            with pytest.raises(
                oauth.ProviderOAuthError,
                match={
                    "different_account": "account_mismatch",
                    "imap_rejected": "mail_check_failed",
                    "disabled": "connection_denied",
                }[case],
            ):
                await call
            assert secret.secret_encrypted == "old ciphertext" and row.state == "reauth"
            if case == "different_account":
                assert "imap" not in hits
            if case == "disabled":
                assert not hits and not row.is_active


@pytest.mark.parametrize("revoke_web", [False, True])
async def test_real_calendar_actor_contract_and_targeted_method(configured, actor_scope, revoke_web):
    from urllib.parse import urlsplit

    from app.services.calendar.contracts import YandexConnect
    from app.services.calendar.service import CalendarService
    from app.services.planner.tasks import PlannerConflict

    row = WorkspaceConnection(
        id=72,
        tenant_id=6,
        owner_user_id=9,
        provider_id="yandex_calendar",
        auth_method="oauth2",
        account_key="cal:72",
        config={"calendar_id": "/calendars/fixture/work/", "read_only": True},
        state="reauth",
        is_active=True,
    )
    secret = WorkspaceConnectionSecret(connection_id=72, secret_encrypted="original ciphertext")
    db = _DatabaseBoundary(row, secret)
    configured.setattr(oauth, "async_session_maker", lambda: db)
    assert await oauth._authorize_calendar_create() == (6, 9)

    # An authorized but incompatible manual form must not overwrite the OAuth secret.
    with pytest.raises(PlannerConflict, match="calendar_identity_immutable"):
        await CalendarService().connect_yandex(
            YandexConnect(
                connection_id=72,
                calendar_id=row.config["calendar_id"],
                login="fixture@example.test",
                app_password="synthetic-password",
                read_only=True,
            ),
            session=db,
        )
    assert secret.secret_encrypted == "original ciphertext" and row.auth_method == "oauth2"

    row.auth_method = "app_password"
    with pytest.raises(oauth.ProviderOAuthError, match="connection_denied"):
        await oauth.start_provider_oauth(
            provider_id="yandex_calendar",
            tenant_id=6,
            actor_id=9,
            session_id="session",
            connection_id=72,
            setup=("read_only", ""),
        )
    row.auth_method = "oauth2"
    with pytest.raises(oauth.ProviderOAuthError, match="calendar_reselect"):
        await oauth.start_provider_oauth(
            provider_id="yandex_calendar", tenant_id=6, actor_id=9, session_id="session", connection_id=72
        )
    assert secret.secret_encrypted == "original ciphertext"
    row.config.update(calendar_id="019eb15f-5bb9-7a98-b605-e9a81961f7c4", calendar_api="rest")
    row.owner_user_id = 10
    with pytest.raises(oauth.ProviderOAuthError, match="connection_denied"):
        await oauth.start_provider_oauth(
            provider_id="yandex_calendar",
            tenant_id=6,
            actor_id=9,
            session_id="session",
            connection_id=72,
            setup=("read_only", ""),
        )
    row.owner_user_id = 9

    start = await oauth.start_provider_oauth(
        provider_id="yandex_calendar",
        tenant_id=6,
        actor_id=9,
        session_id="session",
        connection_id=72,
        setup=("read_only", ""),
    )
    state = parse_qs(urlsplit(start).query)["state"][0]

    class CalendarBoundary:
        async def discover(self):
            db.web_member = not revoke_web
            return [{"id": row.config["calendar_id"], "label": "Fixture"}]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"access_token": "new-synthetic-access"}))
    ) as client:
        completion = oauth.complete_yandex_calendar_oauth(
            tenant_id=6,
            actor_id=9,
            session_id="session",
            state=state,
            code="synthetic-code",
            cancelled=False,
            http_client=client,
            resolver=dns_boundary,
            calendar_factory=lambda token: CalendarBoundary(),
        )
        if revoke_web:
            with pytest.raises(PermissionError, match="planner_denied"):
                await completion
            assert secret.secret_encrypted == "original ciphertext" and row.state == "reauth"
            return
        result = await completion
    assert result == {"connection_id": 72, "calendar_id": "019eb15f-5bb9-7a98-b605-e9a81961f7c4", "state": "verified"}
    assert row.owner_user_id == 9 and row.config["read_only"] is True and row.config["write_consent"] is False
    assert decode_secret_bundle(secret.secret_encrypted)["client_id"] == "fixture-calendar"


async def test_calendar_requires_web_membership_before_start(configured, actor_scope):
    db = _DatabaseBoundary(None, None)
    db.web_member = False
    configured.setattr(oauth, "async_session_maker", lambda: db)
    with pytest.raises(PermissionError, match="planner_denied"):
        await oauth.start_provider_oauth(provider_id="yandex_calendar", tenant_id=6, actor_id=9, session_id="session")


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    "raw_id",
    ["", "0", "-1", "+1", " 1 ", "²", "١", "2147483648", "9" * 5000, "2147483647"],
    ids=["empty", "zero", "negative", "plus", "spaces", "superscript", "arabic", "overflow", "oversized", "maximum"],
)
async def test_oauth_web_form_rejects_invalid_id_before_database(configured, actor_scope, provider, raw_id):
    from types import SimpleNamespace
    from urllib.parse import urlencode

    from starlette.requests import Request

    from app.admin.csrf import SESSION_ID_KEY, CSRFTokenManager
    from app.web import settings as web

    valid = raw_id == "2147483647"
    row = WorkspaceConnection(
        id=2147483647,
        tenant_id=6,
        owner_user_id=9,
        provider_id=provider,
        auth_method="oauth2",
        state="reauth",
        is_active=True,
        account_key="fixture",
    )
    db = _DatabaseBoundary(row, None)
    configured.setattr(oauth, "async_session_maker", lambda: db if valid else pytest.fail("Unexpected database read"))
    manager = CSRFTokenManager("fixture-secret")
    data = urlencode({"connection_id": raw_id, "_csrf": manager.generate_token("session")}).encode()

    async def receive():
        return {"type": "http.request", "body": data, "more_body": False}

    request = Request(
        dict(
            type="http",
            method="POST",
            query_string=b"",
            session={SESSION_ID_KEY: "session"},
            headers=[(b"content-type", b"application/x-www-form-urlencoded")],
            app=SimpleNamespace(state=SimpleNamespace(csrf_manager=manager)),
        ),
        receive=receive,
    )
    request.state.web_user = SimpleNamespace(id=9, is_active=True)
    request.state.tenant_id = 6
    request.state.web_perms = SimpleNamespace(can=lambda model, action: (model, action) == ("plannertask", "create"))
    if provider == "yandex_mail":
        response = await web.mail_oauth_start(request, provider)
    else:
        response = await web.yandex_calendar_oauth_start(request)
    if valid:
        assert response.status_code == 303 and response.headers["location"].startswith("https://oauth.yandex.ru/")
    else:
        assert response.status_code == 400 and "location" not in response.headers
