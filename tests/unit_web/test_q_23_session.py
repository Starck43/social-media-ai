"""Session expiry with real middleware, browser scripts and an isolated VK callback."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import pytest
from playwright.sync_api import sync_playwright
from starlette.requests import Request

from app.admin.csrf import CSRFTokenManager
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
        request = Request(
            {
                "type": "http",
                "query_string": ("next=" + target).encode(),
                "session": {},
                "app": NS(state=NS(csrf_manager=CSRFTokenManager("synthetic-only"))),
            }
        )
        assert await auth.login_page(request) == (target if target in ("/sources", "/web/tasks") else None)


@pytest.mark.parametrize("target", ["/web/", "/app/sources/7/dialog", "/app%23fragment", "/app%3Fnext=bad", "/apple"])
async def test_login_target_boundaries(monkeypatch, target):
    monkeypatch.setattr(auth, "render", lambda request, template, **kwargs: kwargs["next"])
    request = Request(
        {
            "type": "http",
            "query_string": ("next=" + target).encode(),
            "session": {},
            "app": NS(state=NS(csrf_manager=CSRFTokenManager("synthetic-only"))),
        }
    )
    assert await auth.login_page(request) == ("/web/" if target == "/web/" else None)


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


@pytest.mark.parametrize("width,mode", [(390, "expired"), (1280, "redirect"), (1280, "htmx"), (390, "frame")])
def test_login_replaces_page_before_modal(width, mode):
    html = """<script src="/web-session.js"></script>
    <dialog id="sources-dialog"><div data-sources-dialog-content></div></dialog>
    <dialog id="source-detail-dialog"><div data-source-detail-content></div></dialog>
    <button data-source-dialog-url="/detail">Open</button>
    <script>HTMLDialogElement.prototype.showModal = () => sessionStorage.opened = 'yes'</script>
    <script src="/sources-dialog.js"></script>"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/detail":
                self.send_response(302 if mode == "redirect" else 401)
                if mode == "redirect":
                    self.send_header("Location", "/web/login")
                else:
                    self.send_header("X-Web-Session", "expired")
                self.end_headers()
                return
            self.send_response(200)
            if path in ("/web-session.js", "/sources-dialog.js"):
                script = ROOT / "app/static/js" / path[1:]
                body = script.read_text() if script.exists() else ""
                self.send_header("Content-Type", "application/javascript")
            else:
                body = html if path == "/sources" else '<script src="/web-session.js"></script><form>Login</form>'
                self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body.encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, sync_playwright() as runtime:
        origin = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            browser = runtime.chromium.launch()
            page = browser.new_page(viewport={"width": width, "height": 800})
            page.goto(origin + "/sources")
            if mode == "frame":
                page.evaluate("""() => document.body.appendChild(document.createElement('iframe')).src='/web/login'""")
            elif mode == "htmx":
                page.evaluate(
                    """() => document.dispatchEvent(new CustomEvent('htmx:beforeOnLoad', {
                    cancelable:true, detail:{xhr:{status:401,getResponseHeader:()=>'expired'}}}))"""
                )
            else:
                page.locator("button").click()
            page.wait_for_url(origin + "/login?next=%2Fsources", timeout=2500)
            assert page.evaluate("sessionStorage.opened") is None
            browser.close()
        finally:
            server.shutdown()
            thread.join()
