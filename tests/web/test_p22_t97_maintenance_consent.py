"""Real account routes on the disposable maintenance cluster."""

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.main import create_application
from app.models.scheduling.agent_task import MaintenanceConsent, MaintenanceSchedule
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
