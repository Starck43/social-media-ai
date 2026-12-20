"""Real account routes on the disposable maintenance cluster."""

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.main import create_application
from app.models.scheduling.maintenance import MaintenanceConsent, MaintenanceSchedule
from app.services.billing.payer import configure_current_personal_account
from app.tasks.bootstrap import ensure_default_tasks
from tests.shared.web_session import session_cookie

pytest_plugins = ("tests.jobs.test_p22_t97_identity_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

ACCOUNT = "/web/settings?tab=account"


@pytest.fixture
async def account(paid, workspace):
    with workspace.scope():
        await ensure_default_tasks(workspace.tenants[0].id)
    async with AsyncClient(transport=ASGITransport(app=create_application()), base_url="http://testserver") as client:
        login(client, workspace.user, workspace.tenants[0])
        yield client


def login(client, user, tenant):
    client.cookies.clear()
    client.cookies.set("session", session_cookie(user, tenant.id), domain="testserver.local")


async def controls(client):
    page = await client.get(ACCOUNT)
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    return BeautifulSoup(page.text, "html.parser").select("#maintenance-payers form")


def fields(form):
    return {item["name"]: item["value"] for item in form.select("input[name]")}


async def history():
    async with async_session_maker() as db:
        return (await db.scalars(select(MaintenanceConsent).order_by(MaintenanceConsent.id))).all()


async def test_grant_and_revoke_are_separate_and_replay_safe(account, workspace):
    forms = await controls(account)
    assert len(forms) == 2 and not await history()
    first, second = forms
    assert first["data-confirm"] and first["data-confirm-label"] and first["data-confirm-title"]
    assert first["action"].endswith("/grant") and second["action"] != first["action"]
    data = fields(first)
    url = first["action"]
    assert (await account.post(url, data=data | {"_csrf": ""})).status_code == 403
    assert (await account.post(url, data=data | {"confirmation": "invalid"})).status_code == 409
    assert (await account.post(second["action"], data=data)).status_code == 409
    assert (await account.post(url.replace("/grant", "/revoke"), data=data)).status_code == 409
    assert not await history()
    response = await account.post(url, data=data)
    assert response.status_code == 303 and response.headers["location"] == ACCOUNT + "#maintenance-payers"
    (consent,) = await history()
    assert consent.payer_user_id == workspace.user.id and not consent.revoked
    assert consent.tenant_id == workspace.tenants[0].id
    async with async_session_maker() as db:
        schedule = await db.get(MaintenanceSchedule, consent.schedule_id)
        assert schedule.last_job_id is None and schedule.last_consent_id is None
    revoke, untouched = await controls(account)
    assert revoke["action"].endswith("/revoke") and untouched["action"] == second["action"]
    assert (await account.post(revoke["action"], data=fields(revoke))).status_code == 303
    assert (await account.post(url, data=data)).status_code == 409
    assert (await account.post(revoke["action"], data=fields(revoke))).status_code == 409
    assert [row.revoked for row in await history()] == [False, True]


async def test_stale_account_workspace_and_actor_cannot_grant(account, workspace, monkeypatch):
    form = (await controls(account))[0]
    url, data = form["action"], fields(form)
    login(account, workspace.user, workspace.tenants[1])
    assert (await account.post(url, data=data)).status_code == 409
    login(account, workspace.other_user, workspace.tenants[0])
    assert not await controls(account)
    assert (await account.post(url, data=data)).status_code == 409
    login(account, workspace.user, workspace.tenants[0])
    with workspace.scope():
        await configure_current_personal_account("0")
    assert (await account.post(url, data=data)).status_code == 409
    assert "без лимита" in (await controls(account))[0]["data-confirm"].lower()
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    assert not await controls(account)
    assert (await account.post(url, data=data)).status_code >= 400
    assert not await history()


async def test_payer_can_revoke_after_losing_edit_rights(account, workspace):
    from sqlalchemy import update

    from app.models import TenantUser

    grant = (await controls(account))[0]
    assert (await account.post(grant["action"], data=fields(grant))).status_code == 303
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(TenantUser)
            .where(TenantUser.user_id == workspace.user.id, TenantUser.tenant_id == workspace.tenants[0].id)
            .values(role_id=workspace.viewer_role)
        )
    (revoke,) = await controls(account)
    assert revoke["action"].endswith("/revoke")
    assert (await account.post(revoke["action"], data=fields(revoke))).status_code == 303
    assert not await controls(account)
    assert [row.revoked for row in await history()] == [False, True]


async def test_confirm_and_cancel_in_chromium(account):
    import os
    from urllib.parse import urlsplit

    from playwright.async_api import async_playwright

    posts = []

    async def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "testserver":
            await route.abort()
            return
        if req.method == "POST" and url.path.startswith("/web/billing/maintenance/"):
            result = await account.post(
                req.url, content=req.post_data_buffer, headers={"content-type": req.headers["content-type"]}
            )
            posts.append((url.path, result.status_code))
            # Browser interception handles only the initial request in a redirect
            # chain. Follow the checked Location within the same signed ASGI session.
            assert result.status_code == 303 and result.headers["location"] == ACCOUNT + "#maintenance-payers"
            result = await account.get(result.headers["location"])
            assert result.status_code == 200
        elif req.method == "GET" and (url.path == "/web/settings" or url.path.startswith("/static/")):
            result = await account.get(req.url)
        else:
            await route.abort()
            return
        headers = {k: v for k, v in result.headers.items() if k in ("content-type", "location")}
        await route.fulfill(status=result.status_code, headers=headers, body=result.content)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        try:
            page = await browser.new_page()
            page.set_default_timeout(6000)
            await page.route("**/*", serve)
            await page.goto("http://testserver" + ACCOUNT)
            section = page.locator("#maintenance-payers")
            button = section.locator("button").first
            dialog = page.locator("#ui-confirm")
            for width in (360, 1280):
                await page.set_viewport_size({"width": width, "height": 840})
                for mode in ("light", "dark"):
                    await page.evaluate("mode => window.AppTheme.setMode(mode)", mode)
                    assert await page.evaluate("document.documentElement.classList.contains('dark')") == (
                        mode == "dark"
                    )
                    assert await section.evaluate(
                        "el=>el.scrollWidth<=el.clientWidth+1 && el.getBoundingClientRect().right<=innerWidth"
                    )
                    await button.press("Enter")
                    await dialog.wait_for(state="visible")
                    assert "3 USD" in await dialog.inner_text()
                    await page.keyboard.press("Escape")
                    await dialog.wait_for(state="hidden")
                    assert await button.evaluate("el=>el===document.activeElement")
                    assert not posts
            for action, label in (("grant", "Отозвать согласие"), ("revoke", "Разрешить оплату")):
                await button.click()
                async with page.expect_navigation():
                    await dialog.locator("[data-confirm-accept]").click()
                assert posts[-1][0].endswith("/" + action) and posts[-1][1] == 303
                assert label in await button.inner_text()
            assert len(posts) == 2
            assert [row.revoked for row in await history()] == [False, True]
            await page.route("**/static/js/ui-confirm.js*", lambda route: route.abort())
            await page.goto("http://testserver" + ACCOUNT)
            assert await button.is_disabled()
        finally:
            await browser.close()


async def test_another_eligible_member_cannot_replace_active_consent(account, workspace):
    from sqlalchemy import delete, update

    from app.core.access_catalog import workspace_grants
    from app.core.permissions import permission_scope
    from app.core.tenant_context import tenant_scope
    from app.models import PersonalBillingAccount, TenantUser, WorkspaceRole

    other, tenant = workspace.other_user, workspace.tenants[0]
    original = (await controls(account))[0]
    async with async_session_maker() as db, db.begin():
        role = await db.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "admin"))
        await db.execute(
            update(TenantUser)
            .where(TenantUser.user_id == other.id, TenantUser.tenant_id == tenant.id)
            .values(role_id=role)
        )
    try:
        with tenant_scope(tenant.id), permission_scope(other, member_grants=workspace_grants("admin")):
            await configure_current_personal_account("10")
        login(account, other, tenant)
        concurrent = (await controls(account))[0]
        assert concurrent["action"] == original["action"]
        login(account, workspace.user, tenant)
        assert (await account.post(original["action"], data=fields(original))).status_code == 303
        login(account, other, tenant)
        assert (await account.post(concurrent["action"], data=fields(concurrent))).status_code == 409
        (remaining,) = await controls(account)
        assert remaining["action"] != concurrent["action"]
        assert [row.payer_user_id for row in await history()] == [workspace.user.id]
    finally:
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(PersonalBillingAccount).where(PersonalBillingAccount.user_id == other.id))
