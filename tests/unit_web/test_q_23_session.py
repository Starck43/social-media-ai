"""Session expiry with real middleware, browser scripts and an isolated VK callback."""

from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import pytest
from playwright.sync_api import sync_playwright
from starlette.requests import Request

from app.api.v1.endpoints import social
from app.integrations.oauth.source_return import remember_vk_reconnect
from app.web import auth
from app.web.middleware import TenantUIMiddleware

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("header", ["HX-Request", "X-Source-Reconnect", "X-Sources-Dialog", "Sec-Fetch-Dest"])
async def test_expired_session_never_redirects_fragments(header):
    async def session(scope, receive, send):
        scope["session"] = {"token": "expired"}
        await TenantUIMiddleware(None)(scope, receive, send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=session), base_url="https://app.invalid") as client:
        page = await client.get("/sources")
        assert page.status_code == 302 and page.headers["location"] == "/login?next=%2Fsources"
        response = await client.post(
            "/web/sources/7/dialog", headers={header: "empty" if header == "Sec-Fetch-Dest" else "1"}
        )
        assert response.status_code == 401 and response.headers["x-web-session"] == "expired"
        assert not response.content and "location" not in response.headers


async def test_login_returns_to_page_only(monkeypatch):
    monkeypatch.setattr(auth, "render", lambda request, template, **kwargs: kwargs["next"])
    for target in ("/sources", "/web/tasks", "/web/sources/7/dialog", "//outside.invalid", "/sources/../logout"):
        request = Request({"type": "http", "query_string": ("next=" + target).encode()})
        assert await auth.login_page(request) == (target if target in ("/sources", "/web/tasks") else None)


async def test_vk_timeout_without_secret(monkeypatch, caplog):
    request = Request({"type": "http", "session": {"token": "login", "app_tenant_id": 1}})
    assert remember_vk_reconnect(request, "https://vk.invalid/?state=private-state")
    complete = AsyncMock(side_effect=httpx.ReadTimeout("private-message"))
    monkeypatch.setattr(social, "complete_authorization", complete)
    result = await social.vk_callback(request=request, code="private-code", state="private-state")
    complete.assert_awaited_once_with("private-code", "private-state", device_id=None)
    assert 'data-result="timeout"' in result.body.decode()
    assert "category=timeout" in caplog.text
    assert "private-" not in result.body.decode() + caplog.text


@pytest.mark.parametrize("width,mode", [(390, "expired"), (1280, "redirect"), (1280, "htmx")])
def test_login_replaces_page_before_modal(width, mode):
    home = "https://app.invalid/sources"
    html = """<script src="/web-session.js"></script>
    <dialog id="sources-dialog"><div data-sources-dialog-content></div></dialog>
    <dialog id="source-detail-dialog"><div data-source-detail-content></div></dialog>
    <button data-source-dialog-url="/detail">Open</button>
    <script>HTMLDialogElement.prototype.showModal = () => sessionStorage.opened = 'yes'</script>
    <script src="/sources-dialog.js"></script>"""

    def route(r):
        path = urlsplit(r.request.url).path
        if path.endswith(".js"):
            script = ROOT / "app/static/js" / path[1:]
            return r.fulfill(content_type="application/javascript", body=script.read_text() if script.exists() else "")
        if path == "/detail":
            if mode == "redirect":
                return r.fulfill(status=302, headers={"Location": "/web/login"})
            return r.fulfill(status=401, headers={"X-Web-Session": "expired"})
        return r.fulfill(content_type="text/html", body=html if path == "/sources" else "<form>Login</form>")

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 800})
        page.route("**/*", route)
        page.goto(home)
        if mode == "htmx":
            page.evaluate("""() => document.dispatchEvent(new CustomEvent('htmx:beforeOnLoad', {
                cancelable:true, detail:{xhr:{status:401,getResponseHeader:()=>'expired'}}}))""")
        else:
            page.locator("button").click()
        page.wait_for_url("https://app.invalid/login?next=%2Fsources", timeout=2500)
        assert page.evaluate("sessionStorage.opened") is None
        browser.close()
