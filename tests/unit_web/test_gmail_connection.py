"""Synthetic Gmail account binding and custody; sessions and Google I/O are test doubles."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.integrations.email import gmail_connection as service
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret

__source_only__ = True

ACCOUNT = "fixture@examples.invalid"
SCOPED = dict(tenant_id=77, actor_id=123)
BROWSER = dict(SCOPED, browser_session_id="session-a")


@pytest.fixture
def fake(monkeypatch):
    inventory = SimpleNamespace(row=None, secret=None)
    monkeypatch.setattr(service.settings, "CREDENTIALS_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.setattr(service.settings, "GMAIL_API_ENABLED", True)
    monkeypatch.setattr(service.settings, "GMAIL_API_CLIENT_ID", "fixture-google-app")
    monkeypatch.setattr(service.settings, "GMAIL_API_CLIENT_SECRET", SecretStr("fixture-google-secret"))
    monkeypatch.setattr(service.settings, "PUBLIC_BASE_URL", "https://app.example.test")

    class DB:
        async def get(self, model, key):
            assert model is WorkspaceConnectionSecret and key == 91
            return inventory.secret

        async def flush(self):
            pass

        def add(self, row):
            if isinstance(row, WorkspaceConnection):
                row.id = 91
                inventory.row = row
            else:
                assert isinstance(row, WorkspaceConnectionSecret) and row.connection_id == 91
                inventory.secret = row

        @asynccontextmanager
        async def begin(self):
            yield

    @asynccontextmanager
    async def session():
        yield DB()

    async def slot(db, tenant, actor):
        return inventory.row if (tenant, actor) == (77, 123) else None

    client = service.GmailConnectionService()
    auth = AsyncMock()
    post = AsyncMock(
        return_value=(
            200,
            dict(
                access_token="fixture-access",
                refresh_token="fixture-refresh",
                expires_in=3600,
                token_type="Bearer",
                scope=service.GMAIL_SCOPE,
            ),
        )
    )
    profile, preview = AsyncMock(return_value=ACCOUNT), AsyncMock(return_value=())
    monkeypatch.setattr(service, "async_session_maker", session)
    monkeypatch.setattr(service, "_locked_slot", slot)
    monkeypatch.setattr(service, "_authorize_personal", auth)
    monkeypatch.setattr(service, "verify_gmail_account", profile)
    monkeypatch.setattr(service, "read_gmail_headers", preview)
    monkeypatch.setattr(client, "_post", post)
    return SimpleNamespace(client=client, inventory=inventory, auth=auth, post=post, profile=profile, preview=preview)


async def start(fake):
    url = urlsplit(await fake.client.start(**BROWSER))
    assert url.scheme == "https" and url.hostname == "accounts.google.com"
    fields = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert fields["redirect_uri"] == "https://app.example.test/settings/oauth/gmail/callback"
    assert fields["scope"] == service.GMAIL_SCOPE
    assert fields["include_granted_scopes"] == "false"
    assert fields["access_type"] == "offline"
    assert fields["code_challenge_method"] == "S256" and len(fields["code_challenge"]) == 43
    return fields["state"]


async def connect(fake):
    state = await start(fake)
    return await fake.client.callback(**BROWSER, state=state, code="fixture-code")


@pytest.mark.asyncio
async def test_connect_requires_actual_gmail_profile_and_keeps_tokens_only_in_vault(fake):
    assert await connect(fake) == ACCOUNT
    row, secret = fake.inventory.row, fake.inventory.secret
    assert (row.tenant_id, row.owner_user_id, row.provider_id) == (77, 123, "gmail_api")
    assert row.state == "verified" and row.config["account_login"] == ACCOUNT
    assert "fixture-access" not in repr(row.config)
    assert "fixture-refresh" not in secret.secret_encrypted
    bundle = service.decode_secret_bundle(secret.secret_encrypted)
    assert bundle["access_token"] == "fixture-access" and bundle["scope"] == service.GMAIL_SCOPE
    fake.profile.assert_awaited_once_with("fixture-access")
    assert fake.post.await_args.args[0] == "https://oauth2.googleapis.com/token"


@pytest.mark.asyncio
@pytest.mark.parametrize("swap", [{"tenant_id": 78}, {"actor_id": 124}, {"browser_session_id": "session-b"}])
async def test_state_rejects_cross_scope_before_provider_io(fake, swap):
    state = await start(fake)
    with pytest.raises(service.GmailConnectionError, match="^oauth_state_invalid$"):
        await fake.client.callback(**{**BROWSER, **swap}, state=state, code="fixture-code")
    assert fake.inventory.row is None
    fake.post.assert_not_called()


@pytest.mark.asyncio
async def test_cancellation_consumes_state_and_leaves_no_connection(fake):
    state = await start(fake)
    assert await fake.client.callback(**BROWSER, state=state, cancelled=True) is None
    with pytest.raises(service.GmailConnectionError, match="^oauth_state_invalid$"):
        await fake.client.callback(**BROWSER, state=state, code="fixture-code")
    assert fake.inventory.row is None
    fake.post.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["", "https://mail.google.com/", service.GMAIL_SCOPE + " other"])
async def test_excessive_or_missing_token_scope_never_reads_gmail(fake, scope):
    fake.post.return_value[1]["scope"] = scope
    with pytest.raises(service.GmailConnectionError, match="^oauth_scope_mismatch$"):
        await connect(fake)
    fake.profile.assert_not_called()
    assert fake.inventory.row is None and fake.inventory.secret is None


@pytest.mark.asyncio
async def test_provider_refusal_never_stores_unverified_token(fake):
    fake.profile.side_effect = service.GmailAPIError("gmail_access_denied")
    with pytest.raises(service.GmailConnectionError, match="^gmail_access_denied$"):
        await connect(fake)
    assert fake.inventory.row is None and fake.inventory.secret is None


@pytest.mark.asyncio
async def test_reauth_cannot_replace_account_and_disconnected_attempt_cannot_reopen(fake):
    await connect(fake)
    old = fake.inventory.secret.secret_encrypted
    fake.profile.return_value = "other@examples.invalid"
    with pytest.raises(service.GmailConnectionError, match="^oauth_account_mismatch$"):
        await connect(fake)
    assert fake.inventory.row.config["account_login"] == ACCOUNT
    assert fake.inventory.secret.secret_encrypted == old
    pending = await start(fake)
    fake.post.reset_mock()
    await fake.client.disconnect(**SCOPED)
    with pytest.raises(service.GmailConnectionError, match="^oauth_state_invalid$"):
        await fake.client.callback(**BROWSER, state=pending, code="fixture-code")
    fake.post.assert_not_called()
    assert not fake.inventory.row.is_active and fake.inventory.secret.secret_encrypted == ""
    assert "account_login" not in fake.inventory.row.config


@pytest.mark.asyncio
async def test_refresh_checks_same_mailbox_and_preview_is_transient(fake):
    await connect(fake)
    expired = datetime.now(timezone.utc) - timedelta(seconds=1)
    stored = fake.inventory.secret
    stored.secret_encrypted = service.encode_secret_bundle(
        access_token="old-access", refresh_token="fixture-refresh", expires_at=expired, scope=service.GMAIL_SCOPE
    )
    fake.post.return_value = 200, dict(access_token="rotated-access", expires_in=3600, token_type="bearer")
    fake.profile.reset_mock()
    await fake.client.preview(**SCOPED)
    fake.profile.assert_awaited_once_with("rotated-access")
    fake.preview.assert_awaited_once_with("rotated-access", expected_email=ACCOUNT, limit=10)
    assert service.decode_secret_bundle(stored.secret_encrypted)["refresh_token"] == "fixture-refresh"
    old = stored.secret_encrypted
    fake.preview.side_effect = service.GmailAPIError("gmail_account_mismatch")
    with pytest.raises(service.GmailConnectionError, match="^gmail_account_mismatch$"):
        await fake.client.preview(**SCOPED)
    assert fake.inventory.row.state == "reauth" and stored.secret_encrypted == old


@pytest.mark.asyncio
async def test_permission_lost_during_callback_no_exchange_or_saved_grant(fake):
    pending = await start(fake)
    fake.auth.side_effect = service.GmailConnectionError("connection_denied")
    with pytest.raises(service.GmailConnectionError, match="^connection_denied$"):
        await fake.client.callback(**BROWSER, state=pending, code="fixture-code")
    fake.post.assert_not_called()


@pytest.mark.parametrize(
    "origin", ["http://app.example.test", "https://abc@app.example.test", "https://example.test/bad"]
)
def test_gmail_flags_and_origin_fail_closed(fake, monkeypatch, origin):
    monkeypatch.setattr(service.settings, "PUBLIC_BASE_URL", origin)
    assert not service.gmail_configured()


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "/web"])
async def test_expired_callback_does_not_propagate_authorization_to_login(prefix, monkeypatch):
    import httpx
    from fastapi import FastAPI

    from app.web.middleware import TenantUIMiddleware

    app = FastAPI()
    middleware = TenantUIMiddleware(app)
    monkeypatch.setattr(middleware, "_resolve_user", AsyncMock(return_value=None))

    @app.get(prefix + "/settings/oauth/gmail/callback")
    async def callback():
        pytest.fail("callback entered without authenticated session")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=middleware), base_url="https://app.example.test"
    ) as client:
        response = await client.get(
            prefix + "/settings/oauth/gmail/callback",
            params={"code": "fixture-code-private", "state": "fixture-state-private"},
        )
    assert response.status_code == 401
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "location" not in response.headers
    assert "fixture-code-private" not in response.text
    assert "fixture-state-private" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "cancel", "error", "wrong_scope"])
async def test_actual_web_callback_and_opt_in_preview_with_synthetic_google(fake, monkeypatch, outcome):
    import httpx
    from fastapi import FastAPI, Request
    from starlette.middleware.sessions import SessionMiddleware

    from app.admin.csrf import CSRFTokenManager, issue_token
    from app.integrations.email import gmail_api
    from app.web import gmail_settings
    from tests.shared.settings_layout_fixtures import environment

    app = FastAPI()
    app.include_router(gmail_settings.router, prefix="/settings/oauth")
    app.state.csrf_manager = CSRFTokenManager("fictional-csrf-signing-key")
    monkeypatch.setattr(gmail_settings, "gmail_connection", fake.client)

    @app.middleware("http")
    async def with_actor(req, call_next):
        req.state.web_user = SimpleNamespace(id=123, is_active=True)
        req.state.tenant_id = 77
        req.state.tenant = SimpleNamespace(id=77, is_active=True)
        req.state.memberships = [SimpleNamespace(tenant_id=77, user_id=123, channel="web", is_active=True)]
        req.state.web_perms = SimpleNamespace(can=lambda model, action: model == "source")
        return await call_next(req)

    app.add_middleware(SessionMiddleware, secret_key="fictional-fixture-cookie-session-secret")

    @app.get("/fixture/csrf")
    async def csrf(request: Request):
        return {"csrf": issue_token(request)}

    original_http = httpx.AsyncClient
    provider_calls = []

    def provider_response(req):
        assert req.url.scheme == "https" and req.url.host == "gmail.googleapis.com"
        assert req.method == "GET" and req.headers["Authorization"] == "Bearer fixture-access"
        path = req.url.path.removeprefix("/gmail/v1/users/me/")
        provider_calls.append(path)
        if path == "profile":
            if outcome == "error":
                return httpx.Response(403)
            return httpx.Response(200, json={"emailAddress": ACCOUNT})
        if path == "messages":
            assert req.url.params["maxResults"] == "10"
            return httpx.Response(200, json={"messages": [{"id": "fixture-1", "threadId": "fixture-thread"}]})
        assert path == "messages/fixture-1"
        assert req.url.params.get_list("metadataHeaders") == ["From", "Subject", "Date"]
        return httpx.Response(
            200,
            json={
                "id": "fixture-1",
                "threadId": "fixture-thread",
                "payload": {"headers": [{"name": "Subject", "value": "<script>fiction</script>"}]},
            },
        )

    monkeypatch.setattr(service, "verify_gmail_account", gmail_api.verify_gmail_account)
    monkeypatch.setattr(service, "read_gmail_headers", gmail_api.read_gmail_headers)
    monkeypatch.setattr(
        gmail_api.httpx,
        "AsyncClient",
        lambda **kwargs: original_http(**kwargs, transport=httpx.MockTransport(provider_response)),
    )
    from fastapi.responses import HTMLResponse

    monkeypatch.setattr(
        gmail_settings,
        "render",
        lambda request, template, **ctx: HTMLResponse(environment().get_template(template).render(**ctx)),
    )
    if outcome == "wrong_scope":
        fake.post.return_value[1]["scope"] = service.GMAIL_SCOPE + " https://mail.google.com/"

    async with original_http(transport=httpx.ASGITransport(app=app), base_url="https://app.example.test") as client:
        binding = {
            "_csrf": (await client.get("/fixture/csrf")).json()["csrf"],
            "actor_id": "123",
            "tenant_id": "77",
        }
        root = "/settings/oauth/gmail"
        started = await client.post(root + "/start", data=binding)
        assert started.status_code == 303 and not provider_calls
        state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]
        query = {"state": state, **({"error": "access_denied"} if outcome == "cancel" else {"code": "fiction-code"})}
        returned = await client.get(root + "/callback", params=query)
        assert returned.status_code == 303
        assert returned.headers["location"] == "/web/settings?tab=connections#conn-ws-gmail"
        assert returned.headers["referrer-policy"] == "no-referrer"
        assert "fiction-code" not in returned.text
        assert provider_calls == (["profile"] if outcome in {"success", "error"} else [])
        assert (fake.inventory.row is not None) == (outcome == "success")
        if outcome == "success":
            before = fake.inventory.secret.secret_encrypted
            response = await client.post(
                root + "/preview",
                data=binding,
                headers={"X-Source-Connect": "gmail", "X-Connector-Surface": "settings"},
            )
            assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
            assert "&lt;script&gt;fiction&lt;/script&gt;" in response.text and "<script>fiction" not in response.text
            assert provider_calls == ["profile", "profile", "messages", "messages/fixture-1"]
            assert fake.inventory.secret.secret_encrypted == before
