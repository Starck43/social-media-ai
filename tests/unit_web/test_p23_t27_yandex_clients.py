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
    conn = WorkspaceConnection(id=7, provider_id=provider, state="verified", is_active=True)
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
