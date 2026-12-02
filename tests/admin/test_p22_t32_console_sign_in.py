"""P22-T32: the console sign-in page stays outside the web tenant middleware.

The P22-T29 move widened `TenantUIMiddleware` to every path except infrastructure,
which made an anonymous `GET /admin/login` answer `302 /login?next=…` before
sqladmin could render its own sign-in page (`/login` no longer exists). Prepared
ASGI routing test: no database and no provider call.
"""

from httpx import ASGITransport, AsyncClient

from app.main import create_application
from app.web.middleware import SKIP_PREFIXES

__source_only__ = True


def test_the_console_prefix_is_outside_the_web_middleware() -> None:
    assert "/admin/" in SKIP_PREFIXES


async def test_console_sign_in_reaches_the_admin_login_page() -> None:
    async with AsyncClient(transport=ASGITransport(app=create_application()), base_url="http://testserver") as client:
        result = await client.get("/admin/login", follow_redirects=False)

    assert result.status_code == 200
    assert 'name="csrf_token"' in result.text
    assert "/login?next" not in result.headers.get("location", "")


async def test_console_logout_is_not_sent_to_the_web_login() -> None:
    async with AsyncClient(transport=ASGITransport(app=create_application()), base_url="http://testserver") as client:
        result = await client.get("/admin/logout", follow_redirects=False)

    assert not (result.status_code in (301, 302, 303, 307) and "/login" in result.headers.get("location", ""))


async def test_a_private_web_page_still_redirects_to_the_web_login() -> None:
    async with AsyncClient(transport=ASGITransport(app=create_application()), base_url="http://testserver") as client:
        result = await client.get("/web/settings", follow_redirects=False)

    assert result.status_code == 302
    assert result.headers["location"].startswith("/web/login?next=")
