"""Settings entry path using synthetic actors and Google responses; no DB or network."""

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, context, environment, offline

__source_only__ = True
URL = "https://fixture.test/web/settings?tab=connections"
GMAIL = "/settings/oauth/gmail"
BACK = "/web/settings?tab=connections#conn-ws-gmail"
FAKE_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth?state=fixture-state"
SCOPE_HEADERS = {
    "X-Source-Connect": "gmail",
    "X-Connector-Surface": "settings",
    "X-App-Workspace": "7",
    "X-App-User": "101",
}
MESSAGE = NS(
    subject="<script>not executable</script>", from_header="fixture@example.test", date="Wed, 02 Sep 2026 10:00:00 GMT"
)


@pytest.fixture
def asgi_lane(monkeypatch):
    from app.admin.csrf import SESSION_ID_KEY, CSRFTokenManager
    from app.web import gmail_settings, settings_oauth

    app = FastAPI()
    app.include_router(settings_oauth.router)
    app.state.csrf_manager = CSRFTokenManager("fixture-not-an-application-key")
    session = {SESSION_ID_KEY: "fixture-session-A"}
    action = {
        "_csrf": app.state.csrf_manager.generate_token(session_id=session[SESSION_ID_KEY]),
        "tenant_id": "7",
        "actor_id": "101",
    }
    principal = {"id": 101, "tenant": 7, "member": True, "can_create": True}
    service = NS(
        start=AsyncMock(return_value=FAKE_AUTHORIZE),
        callback=AsyncMock(return_value="mailbox@example.test"),
        preview=AsyncMock(return_value=(MESSAGE,)),
        disconnect=AsyncMock(),
    )
    monkeypatch.setattr(gmail_settings, "gmail_connection", service)
    enabled = {"flag": True}
    monkeypatch.setattr(gmail_settings, "gmail_configured", lambda: enabled["flag"])
    monkeypatch.setattr(
        gmail_settings,
        "render",
        lambda req, template, **ctx: HTMLResponse(environment().get_template(template).render(**ctx)),
    )

    @app.middleware("http")
    async def fictional_context(req, call_next):
        req.scope["session"] = session
        actor, tenant = principal["id"], principal["tenant"]
        req.state.web_user = NS(id=actor, is_active=True, username="fiction")
        req.state.tenant_id = tenant
        req.state.tenant = NS(id=tenant, is_active=True)
        req.state.memberships = [NS(tenant_id=tenant, user_id=actor, channel="web", is_active=principal["member"])]
        req.state.web_perms = NS(can=lambda model, action: principal["can_create"] and model == "source")
        return await call_next(req)

    async def post(path, data=None, headers=None, content=None):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.test") as client:
            return await client.post(path, data=data, content=content, headers=headers)

    async def get(path, **query):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.test") as client:
            return await client.get(path, params=query)

    return NS(
        post=post,
        get=get,
        service=service,
        session=session,
        principal=principal,
        enabled=enabled,
        action=action,
        session_key=SESSION_ID_KEY,
    )


def test_start_requires_posted_scope_permission_and_csrf(asgi_lane):
    lane = asgi_lane

    async def check():
        for bad in (
            {},
            {**lane.action, "_csrf": "bad"},
            {**lane.action, "tenant_id": "8"},
            {**lane.action, "actor_id": "102"},
            {**lane.action, "redirect_uri": "https://wrong.example.test"},
            {**lane.action, "connection_id": "1"},
        ):
            assert (await lane.post(GMAIL + "/start", data=bad)).status_code == 403
        duplicate = urlencode([*lane.action.items(), ("actor_id", "102")])
        reply = await lane.post(
            GMAIL + "/start", content=duplicate, headers={"Content-Type": "application/x-www-form-urlencoded"}
        )
        assert reply.status_code == 403
        lane.principal["can_create"] = False
        assert (await lane.post(GMAIL + "/start", data=lane.action)).status_code == 403
        lane.principal["can_create"], lane.principal["member"] = True, False
        assert (await lane.post(GMAIL + "/start", data=lane.action)).status_code == 403
        lane.principal["member"] = True
        original_session = lane.session[lane.session_key]
        lane.session[lane.session_key] = "fixture-session-B"
        assert (await lane.post(GMAIL + "/start", data=lane.action)).status_code == 403
        lane.session[lane.session_key] = original_session
        lane.service.start.assert_not_called()

        lane.enabled["flag"] = False
        reply = await lane.post(GMAIL + "/start", data=lane.action)
        assert (reply.status_code, reply.headers["location"]) == (303, BACK)
        assert "не настроен" in lane.session["_flashes"][-1]["text"]
        lane.service.start.assert_not_called()
        lane.enabled["flag"] = True
        reply = await lane.post(GMAIL + "/start", data=lane.action)
        assert (reply.status_code, reply.headers["location"]) == (303, FAKE_AUTHORIZE)
        assert reply.headers["cache-control"] == "private, no-store"
        assert reply.headers["referrer-policy"] == "no-referrer"
        lane.service.start.assert_awaited_once_with(
            tenant_id=7, actor_id=101, browser_session_id=lane.session["_gmail_oauth_browser"]
        )

    asyncio.run(check())


@pytest.mark.parametrize(
    ("query", "value", "kind"),
    [
        ({"code": "fake-code"}, "mailbox@example.test", "success"),
        ({"error": "access_denied"}, None, "info"),
        ({"error": "server_error"}, None, "error"),
    ],
)
def test_callback_returns_to_settings_and_does_not_echo_provider_input(asgi_lane, query, value, kind):
    lane = asgi_lane

    async def check():
        no_browser = await lane.get(GMAIL + "/callback", state="fixture-state", **query)
        assert no_browser.headers["location"] == BACK
        lane.service.callback.assert_not_called()
        await lane.post(GMAIL + "/start", data=lane.action)
        lane.service.callback.return_value = value
        reply = await lane.get(GMAIL + "/callback", state="fixture-state", **query)
        assert (reply.status_code, reply.headers["location"]) == (303, BACK)
        assert reply.headers["referrer-policy"] == "no-referrer"
        notice = lane.session["_flashes"][-1]
        assert notice["kind"] == kind and "fake-code" not in notice["text"]
        lane.service.callback.assert_awaited_once_with(
            tenant_id=7,
            actor_id=101,
            browser_session_id=lane.session["_gmail_oauth_browser"],
            state="fixture-state",
            code=query.get("code", ""),
            cancelled=query.get("error") == "access_denied",
        )

    asyncio.run(check())


def test_preview_is_transient_and_disconnect_never_revokes_other_workspaces(asgi_lane):
    lane = asgi_lane

    async def check():
        for headers in ({}, {**SCOPE_HEADERS, "X-App-Workspace": "9"}, {**SCOPE_HEADERS, "X-Source-Connect": "email"}):
            reply = await lane.post(GMAIL + "/preview", data=lane.action, headers=headers)
            assert reply.status_code == 403
        lane.service.preview.assert_not_called()
        reply = await lane.post(GMAIL + "/preview", data=lane.action, headers=SCOPE_HEADERS)
        assert reply.status_code == 200 and reply.headers["cache-control"] == "private, no-store"
        assert 'data-connector-platform="gmail"' in reply.text
        assert "&lt;script&gt;not executable&lt;/script&gt;" in reply.text
        assert "<script>" not in reply.text and set(lane.session) == {lane.session_key}
        lane.service.preview.assert_awaited_once_with(tenant_id=7, actor_id=101)
        reply = await lane.post(GMAIL + "/disconnect", data={**lane.action, "revoke_external": "true"})
        assert reply.status_code == 403
        lane.service.disconnect.assert_not_called()
        reply = await lane.post(GMAIL + "/disconnect", data=lane.action)
        assert (reply.status_code, reply.headers["location"]) == (303, BACK)
        lane.service.disconnect.assert_awaited_once_with(tenant_id=7, actor_id=101)

    asyncio.run(check())


@pytest.mark.parametrize(("width", "theme"), [(390, "dark"), (1440, "light")])
def test_gmail_tile_starts_google_and_restores_same_dialog_with_header_preview(width, theme):
    from app.integrations.catalog import WORKSPACE_PROVIDERS
    from app.web.settings_connector_cards import expand_mail_cards

    ctx = context("connections")
    ctx["request"].state = NS(tenant_id=7, web_user=NS(id=101))
    conn = ctx["connections"][0]
    raw = dict(conn, platform="email", plan_allowed=True, status=None, provider_forms=WORKSPACE_PROVIDERS)
    ctx.update(workspace_connection_rows=[], workspace_connection_write=True, workspace_providers=WORKSPACE_PROVIDERS)
    env = environment()
    vendor = Path(os.environ.get("SETTINGS_TEST_VENDOR_DIR", "/nonexistent"))
    verified = False
    sent = []

    def settings_html(fragment):
        catalog = expand_mail_cards([conn, raw], [], True)
        gmail = next(item for item in catalog if item.get("card_key") == "gmail")
        gmail.update(
            gmail_oauth_offer=True,
            gmail_oauth_state="verified" if verified else "",
            gmail_oauth_account="fictional-mailbox@example.test" if verified else "",
            gmail_oauth_actor=101,
            gmail_oauth_tenant=7,
            gmail_oauth_csrf="fixture-csrf",
        )
        if not fragment:
            html = env.get_template("web/settings.html").render(**dict(ctx, connections=catalog))
            return offline(html).replace("http://fixture.test", "https://fixture.test")
        return env.get_template("web/_source_connect_card.html").render(
            **ctx,
            card=gmail,
            source_connect="gmail",
            settings_dialog=True,
            service_state="connected" if verified else "add",
        )

    def routes(route):
        nonlocal verified
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "fixture.test":
            return route.abort()
        if url.path.startswith("/static/vendor/"):
            asset = vendor / Path(url.path).name
            if asset.is_file():
                return route.fulfill(path=str(asset))
            return route.fulfill(
                content_type="application/javascript",
                body="window.tailwind = {};" if asset.name == "tailwind.js" else "",
            )
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=str(ROOT / "app" / url.path[1:]))
        if url.path == GMAIL + "/start":
            assert req.method == "POST" and req.is_navigation_request()
            assert parse_qs(req.post_data) == {"_csrf": ["fixture-csrf"], "tenant_id": ["7"], "actor_id": ["101"]}
            sent.append("start")
            return route.fulfill(content_type="text/html", body='<script>location.replace("/fixture-google")</script>')
        if url.path == "/fixture-google":
            sent.append("google")
            return route.fulfill(
                content_type="text/html", body='<script>location.replace("/settings/oauth/gmail/callback")</script>'
            )
        if url.path == GMAIL + "/callback":
            verified = True
            sent.append("callback")
            return route.fulfill(content_type="text/html", body=f'<script>location.replace("{BACK}")</script>')
        if url.path == GMAIL + "/preview":
            assert req.method == "POST" and req.headers["x-source-connect"] == "gmail"
            sent.append("preview")
            return route.fulfill(
                content_type="text/html", body=env.get_template("web/_gmail_preview.html").render(messages=[MESSAGE])
            )
        if url.path == "/web/settings":
            return route.fulfill(
                content_type="text/html", body=settings_html(bool(req.headers.get("x-source-connect")))
            )
        return route.fulfill(content_type="application/json", body="{}")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 880})
        page.context.route("**/*", routes)
        page.goto(URL)
        page.evaluate("theme => window.AppTheme.setMode(theme)", theme)
        gmail = page.locator("#conn-ws-gmail [data-source-connect]")
        dialog = page.locator("#source-connect-dialog")
        gmail.click()
        expect(dialog.get_by_role("button", name="Войти через Google")).to_be_visible()
        expect(dialog.locator("input[type=password]")).to_be_hidden()
        dialog.get_by_role("button", name="Войти через Google").click()
        expect(dialog.get_by_text("fictional-mailbox@example.test")).to_be_visible()
        assert page.url == URL
        assert dialog.bounding_box()["width"] <= min(545, width - 16)
        dialog.get_by_role("button", name="Посмотреть заголовки писем").click()
        expect(dialog.get_by_role("heading", name="Заголовки последних писем")).to_be_visible()
        expect(dialog.get_by_text("<script>not executable</script>", exact=True)).to_be_visible()
        expect(dialog.locator("script")).to_have_count(0)
        dialog.get_by_role("button", name="К настройкам Gmail").click()
        expect(dialog.get_by_text("fictional-mailbox@example.test")).to_be_visible()
        page.keyboard.press("Escape")
        expect(gmail).to_be_focused()
        assert sent == ["start", "google", "callback", "preview"]
        browser.close()


@pytest.mark.parametrize(
    "reason,notice",
    [
        ("gmail_api_disabled", "Google Cloud"),
        ("oauth_scope_mismatch", "заголовкам"),
        ("oauth_account_mismatch", "тот же ящик"),
        ("fixture-private-value", "Не удалось проверить"),
    ],
)
def test_callback_offers_safe_remedy(asgi_lane, reason, notice):
    from app.integrations.email.gmail_connection import GmailConnectionError

    lane = asgi_lane

    async def check():
        await lane.post(GMAIL + "/start", data=lane.action)
        lane.service.callback.side_effect = GmailConnectionError(reason)
        res = await lane.get(GMAIL + "/callback", state="fixture-state", code="fake-code")
        assert res.headers["location"] == BACK
        flash = lane.session["_flashes"][-1]
        assert flash["kind"] == "error" and notice in flash["text"]
        assert reason not in flash["text"] and "fake-code" not in flash["text"]

    asyncio.run(check())
