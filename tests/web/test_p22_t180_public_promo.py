"""Public promo against the assembled app, replacing only account persistence."""

import base64
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from itsdangerous import TimestampSigner
from lxml import html

from app.core import database
from app.core.config import settings
from app.core.tenant_context import current_tenant_id, is_bypass
from app.main import create_application
from app.models import Role, User
from app.models.managers.tenant_manager import TenantUserManager
from app.models.tenancy.tenant import Tenant
from app.utils.token import create_tokens_pair
from app.web import auth

__source_only__ = True
ORIGIN = "https://testserver"
PUBLIC_PAGES = (("/", "От задачи"), ("/example", "Пример работы"), ("/tariffs", "Тарифы"))
USERNAME = "Пользователь <demo>"
EMAIL = "hidden-address@example.invalid"


@pytest.fixture
def app_fixture(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_ENABLED", False)
    user = NS(id=711, username=USERNAME, email=EMAIL, is_active=True, role=None)
    inactive = NS(id=712, username="Hidden Inactive", email=EMAIL, is_active=False, role=None)

    async def lookup(*, id):
        return {711: user, 712: inactive}.get(id)

    account_query = AsyncMock(side_effect=lookup)
    prefetch = Mock(return_value=NS(get=account_query))
    monkeypatch.setattr(User, "objects", NS(get=account_query, prefetch_related=prefetch))
    member_rows = AsyncMock(return_value=[])
    monkeypatch.setattr(TenantUserManager, "web_memberships", member_rows)
    return NS(app=create_application(), user=user, accounts=account_query, roles=prefetch, members=member_rows)


def _signed_session(token, key=None):
    data = base64.b64encode(json.dumps({"token": token, "app_tenant_id": 12345}).encode())
    return TimestampSigner(key or settings.SECRET_KEY).sign(data).decode()


def _token(user_id):
    return create_tokens_pair(subject=str(user_id))["access_token"]


def _cookie(token, key=None):
    return {"Cookie": f"session={_signed_session(token, key)}; web_last_workspace=711:912"}


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN, follow_redirects=False)


@pytest.mark.parametrize("path,label", PUBLIC_PAGES)
async def test_public_document_does_not_load_a_workspace(app_fixture, path, label):
    async with _client(app_fixture.app) as client:
        result = await client.get(path)
        head = await client.head(path)
    assert result.status_code == head.status_code == 200
    assert head.content == b""
    assert result.headers["cache-control"] == head.headers["cache-control"] == "private, no-store"
    assert "cookie" in result.headers["vary"].lower()
    assert label in html.fromstring(result.content).xpath("string(//h1)")
    assert 'href="/web/login?next=%2Fweb%2F"' in result.text
    assert not result.headers.get_list("set-cookie")
    assert not app_fixture.accounts.called
    assert not app_fixture.members.called


@pytest.mark.parametrize("path,_label", PUBLIC_PAGES)
async def test_verified_active_identity_only_and_no_tenant_bypass(app_fixture, path, _label):
    async def verified_lookup(*, id):
        assert id == app_fixture.user.id and current_tenant_id() is None and not is_bypass()
        return app_fixture.user

    app_fixture.accounts.side_effect = verified_lookup
    async with _client(app_fixture.app) as client:
        result = await client.get(path, headers=_cookie(_token(711)))
    assert result.status_code == 200
    assert USERNAME in html.fromstring(result.content).xpath('string(//a[contains(@class,"promo-account")])')
    assert "Пользователь &lt;demo&gt;" in result.text
    assert all(value not in result.text for value in [EMAIL, "12345", "711:912"])
    assert result.headers["cache-control"] == "private, no-store"
    assert all(not v.startswith("web_last_workspace=") for v in result.headers.get_list("set-cookie"))
    assert not app_fixture.roles.called
    assert not app_fixture.members.called


@pytest.mark.parametrize("kind", ["forged_cookie", "wrong_jwt", "refresh_token", "inactive"])
async def test_anonymous_header_does_not_trust_cookie_or_inactive_identity(app_fixture, kind):
    token, cookie_key = _token(711), None
    if kind == "forged_cookie":
        cookie_key = "fixture-invalid-cookie-signature"
    elif kind == "wrong_jwt":
        token = jwt.encode(
            {"sub": "711", "type": "access"}, "fixture-invalid-jwt-signature-not-a-secret", settings.ALGORITHM
        )
    elif kind == "refresh_token":
        token = create_tokens_pair(subject="711")["refresh_token"]
    elif kind == "inactive":
        token = _token(712)
    async with _client(app_fixture.app) as client:
        result = await client.get("/", headers=_cookie(token, cookie_key))
    assert result.status_code == 200 and "Войти" in result.text
    assert USERNAME not in result.text and "Hidden Inactive" not in result.text
    assert app_fixture.accounts.await_count == int(kind == "inactive")
    assert not app_fixture.members.called


async def test_entry_routes_keep_dashboard_protected_and_public_scope_exact(app_fixture):
    async with _client(app_fixture.app) as client:
        for path in ("/web/", "/web/tariffs", "/example/private", "/tariffs-extra"):
            response = await client.get(path)
            assert response.status_code == 302 and "/login?next=" in response.headers["location"]
        for verb, path in (("POST", "/"), ("POST", "/example"), ("PUT", "/tariffs")):
            response = await client.request(verb, path)
            assert response.status_code == 302 and response.headers["location"].startswith("/login?")
        for path, target in (
            ("/app", "/web/"),
            ("/app/tasks?filter=mine", "/web/tasks?filter=mine"),
            ("/dashboard", "/web/"),
            ("/dashboard/topic-chains", "/web/"),
        ):
            response = await client.get(path)
            assert response.status_code == 301 and response.headers["location"] == target
        for path in ("/example/", "/tariffs/"):
            response = await client.get(path, follow_redirects=True)
            assert response.status_code == 200 and response.url.path == path.rstrip("/")
        response = await client.get("/web/", headers=_cookie(_token(711)))
        assert response.status_code == 302 and response.headers["location"] == "/invite"
        for path in ("/static/css/promo.css", "/static/js/promo.js", "/static/img/promo-wave.svg"):
            assert (await client.get(path)).status_code == 200
    app_fixture.members.assert_awaited_once_with(711)


@pytest.mark.parametrize(
    "target,expected",
    [
        ("", "/web/"),
        ("/", "/web/"),
        ("/web/tasks", "/web/tasks"),
        ("/web/invite?code=ABCD-2345", "/web/invite?code=ABCD-2345"),
        ("//bad.example/web/", "/web/"),
        ("/web/invite?code=ABCD-2345&next=//bad.example", "/web/"),
        ("/web/tasks#edit", "/web/"),
        ("/tariffs", "/web/"),
    ],
)
async def test_login_uses_same_origin_allowlist_and_never_defaults_to_promo(app_fixture, monkeypatch, target, expected):
    for name in ("guard_login", "clear_login_failures"):
        monkeypatch.setattr(auth, name, AsyncMock())
    authenticate = AsyncMock(return_value=app_fixture.user)
    monkeypatch.setattr(auth, "authenticate", authenticate)
    async with _client(app_fixture.app) as client:
        login = await client.get("/web/login", params={"next": target})
        assert login.status_code == 200 and 'href="/web/register"' in login.text
        fields = html.fromstring(login.content)
        csrf = fields.xpath('//input[@name="_csrf"]/@value')[0]
        response = await client.post(
            "/web/login", data={"username": "fixture", "password": "fixture input", "_csrf": csrf, "next": target}
        )
        assert response.status_code == 302 and response.headers["location"] == expected
        assert response.headers["cache-control"] == "private, no-store"
        assert any("session=" in c for c in response.headers.get_list("set-cookie"))
    authenticate.assert_awaited_once()


async def test_invite_success_and_logout_stay_out_of_promo(app_fixture, monkeypatch):
    redeem = AsyncMock(return_value={"status": "ok", "tenant_id": 19})
    monkeypatch.setattr(auth.TenantInviteManager, "redeem_web", redeem)
    csrf = app_fixture.app.state.csrf_manager.generate_token()
    cookie = _cookie(_token(711))
    async with _client(app_fixture.app) as client:
        join = await client.post("/web/invite", headers=cookie, data={"_csrf": csrf, "code": "ABCD-2345"})
        assert join.status_code == 302 and join.headers["location"] == "/web/"
        assert any(v.startswith("web_last_workspace=") for v in join.headers.get_list("set-cookie"))
        result = await client.post("/web/logout", headers=cookie, data={"_csrf": csrf})
        assert result.status_code == 302 and result.headers["location"] == "/login"
        assert any("session=null" in v and "expires=" in v.lower() for v in result.headers.get_list("set-cookie"))
    redeem.assert_awaited_once_with(code="ABCD-2345", user_id=711)


async def test_registration_and_new_workspace_success_return_to_the_app(app_fixture, monkeypatch):
    create_account = AsyncMock(return_value=app_fixture.user)
    create_workspace = AsyncMock(return_value=33)
    monkeypatch.setattr(
        User,
        "objects",
        NS(
            prefetch_related=Mock(return_value=NS(get=app_fixture.accounts)),
            get_by_username_or_email=AsyncMock(return_value=None),
            exists=AsyncMock(return_value=False),
            create_user=create_account,
        ),
    )
    monkeypatch.setattr(Role, "objects", NS(get=AsyncMock(return_value=NS(id=5))))
    monkeypatch.setattr(auth, "_create_workspace", create_workspace)

    @asynccontextmanager
    async def fake_transaction():
        yield

    @asynccontextmanager
    async def fake_session():
        yield NS(begin=fake_transaction)

    monkeypatch.setattr(database, "async_session_maker", fake_session)
    csrf = app_fixture.app.state.csrf_manager.generate_token()
    async with _client(app_fixture.app) as client:
        response = await client.post(
            "/web/register",
            data={
                "username": "fixture",
                "email": EMAIL,
                "password": "synthetic input",
                "workspace": "Fixture",
                "_csrf": csrf,
            },
        )
        assert response.status_code == 302 and response.headers["location"] == "/web/"
        assert any(v.startswith("session=") for v in response.headers.get_list("set-cookie"))
        response = await client.post("/web/workspaces/new", data={"name": "Fixture 2", "_csrf": csrf})
        assert response.status_code == 302 and response.headers["location"] == "/web/"
    assert create_account.await_count == 1
    assert create_workspace.await_count == 2


async def test_member_login_and_workspace_switch_return_to_private_app(app_fixture, monkeypatch):
    member = NS(tenant_id=41, user_id=711, role=None, is_owner=False, is_active=True)
    app_fixture.members.return_value = [member]
    monkeypatch.setattr(TenantUserManager, "member_grants", AsyncMock(return_value=frozenset()))
    monkeypatch.setattr(auth.tenants, "get", AsyncMock(return_value=NS(id=41, name="Unexposed workspace")))
    csrf = app_fixture.app.state.csrf_manager.generate_token()
    cookie = _cookie(_token(711))
    async with _client(app_fixture.app) as client:
        already_focused = await client.get("/web/login?next=%2Fweb%2Ftasks", headers=cookie)
        assert already_focused.status_code == 302 and already_focused.headers["location"] == "/web/tasks"
        result = await client.post("/web/workspaces/select", headers=cookie, data={"tenant_id": 41, "_csrf": csrf})
        assert result.status_code == 302 and result.headers["location"] == "/web/"
        assert any(v.startswith("web_last_workspace=711:41") for v in result.headers.get_list("set-cookie"))


async def test_catalog_renders_canonical_limits_not_public_prices(app_fixture, monkeypatch):
    # A catalog edit must flow into the public comparison without a new template.
    monkeypatch.setitem(Tenant.PLAN_LIMITS["starter"], "max_sources", 13)
    async with _client(app_fixture.app) as client:
        result = await client.get("/tariffs")
    parsed = html.fromstring(result.content)
    assert parsed.xpath('//h2[starts-with(@id,"promo-plan-")]/text()') == ["Starter", "Pro", "Business"]
    assert parsed.xpath('//div[@data-plan-key="max_sources"]/dd/text()') == ["13", "20", "Без лимита тарифа"]
    assert parsed.xpath('//div[@data-plan-key="retention_days"]/dd/text()') == ["7 дн.", "30 дн.", "90 дн."]
    assert parsed.xpath('//div[@data-plan-key="daily_cost_limit"]/dd/text()') == ["$2", "$20", "Задаёт оператор"]
    assert "Публичная цена подписки не указана" in result.text


@pytest.mark.parametrize("width,theme,motion", [(1280, "dark", "no-preference"), (390, "light", "reduce")])
async def test_public_browser_interactions_no_network_or_mutations(app_fixture, width, theme, motion):
    from playwright.async_api import async_playwright, expect

    traffic = []
    async with _client(app_fixture.app) as client, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_PATH"), args=["--no-sandbox"]
        )
        context = await browser.new_context(viewport={"width": width, "height": 915}, reduced_motion=motion)
        await context.add_init_script(f"localStorage.setItem('theme', {json.dumps(theme)})")
        page = await context.new_page()

        async def route(request_route):
            request = request_route.request
            parts = urlsplit(request.url)
            traffic.append((parts.netloc, parts.path, request.method))
            if parts.netloc != "testserver" or request.method != "GET":
                return await request_route.abort()
            response = await client.get(request.url)
            await request_route.fulfill(
                status=response.status_code, headers=dict(response.headers), body=response.content
            )

        await page.route("**/*", route)
        try:
            await page.goto(ORIGIN)
            assert await page.locator("html").get_attribute("data-theme-preference") == theme
            assert await page.locator("html").evaluate("(node) => node.clientWidth === node.scrollWidth")
            assert (
                await page.get_by_role("link", name="Войти", exact=True).get_attribute("href")
                == "/web/login?next=%2Fweb%2F"
            )
            assert await page.get_by_role("link", name="Начать сейчас").first.get_attribute("href") == "/web/"
            screenshot_dir = os.environ.get("PROMO_SCREENSHOT_DIR")
            if screenshot_dir:
                await page.screenshot(path=Path(screenshot_dir) / f"promo-{width}-{theme}.jpg", full_page=True)
            group = page.get_by_role("group", name="Этапы работы")
            assert await group.locator('[aria-pressed="true"]').count() == 0
            first = group.get_by_role("button", name="Источники")
            await first.focus()
            await page.keyboard.press("Enter")
            await expect(page.get_by_role("heading", name="Читайте не всё, а нужное")).to_be_visible()
            assert await page.locator("#promo-stage-result li").count() == 2
            expected = "none" if motion == "reduce" else "promo-reveal"
            assert (
                await page.locator("#promo-stage-result .promo-reveal").evaluate(
                    "(node) => getComputedStyle(node).animationName"
                )
                == expected
            )
            await page.keyboard.press("Tab")
            await page.keyboard.press("Space")
            await expect(page.get_by_role("heading", name="Отделите частые вопросы от шума")).to_be_visible()
            await page.keyboard.press("Tab")
            await page.keyboard.press("Enter")
            await expect(page.get_by_role("heading", name="Решите, что обсудить с командой")).to_be_visible()
            await page.get_by_role("link", name="Пример работы", exact=True).click()
            await page.wait_for_url("**/example")
            await page.get_by_role("button", name="Веб-исследование").click()
            await expect(page.get_by_role("heading", name="Черновик проверки адреса")).to_be_visible()
            effect = await page.locator(".promo-reveal .promo-transcript > section").evaluate_all(
                "(nodes) => nodes.map((node) => [getComputedStyle(node).animationName, getComputedStyle(node).animationDelay])"
            )
            assert effect == (
                [["none", "0s"]] * 3
                if motion == "reduce"
                else [["promo-reveal", "0s"], ["promo-reveal", "0.13s"], ["promo-reveal", "0.26s"]]
            )
            await page.get_by_role("button", name="Задача команды").click()
            await expect(page.get_by_role("heading", name="План подготовки макета")).to_be_visible()
            await page.get_by_role("button", name="Мониторинг соцсетей").click()
            await expect(page.get_by_role("heading", name="Главная тема: сроки доставки")).to_be_visible()
            assert await page.locator("html").evaluate("(node) => node.clientWidth === node.scrollWidth")
            await page.get_by_role("link", name="Тарифы", exact=True).click()
            await page.wait_for_url("**/tariffs")
            await expect(page.get_by_role("heading", name="Business")).to_be_visible()
            assert await page.locator("html").evaluate("(node) => node.clientWidth === node.scrollWidth")
            assert all(host == "testserver" and method == "GET" for host, _, method in traffic)
            assert all(path in {"/", "/tariffs", "/example"} or path.startswith("/static/") for _, path, _ in traffic)
        finally:
            await browser.close()
