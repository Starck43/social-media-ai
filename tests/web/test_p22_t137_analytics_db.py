"""Signed page -> existing one-analysis POST; requires a migrated disposable PostgreSQL schema."""

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from app.api.v2 import tasks as api
from app.core.config import settings
from app.core.database import async_session_maker
from app.main import create_application
from app.models import AIAnalytics, CollectedItem, Task, TenantUser
from tests.planner.test_p22_t58_result_deletion_db import _raw, _run, _task
from tests.shared.web_session import session_cookie
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_saved_detail_rechecks_exact_access_and_preserves_siblings(workspace, vk_sources, monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    source, _ = vk_sources
    tenant = workspace.tenants[0].id
    task = await _task(workspace, source, analysis=True)
    with workspace.scope():
        admitted = await api.run_task(task, "t137-offline")
    raw = await _raw(tenant, source, suffix="kept", run_id=admitted.job_id)
    async with async_session_maker() as db, db.begin():
        analysis = AIAnalytics(
            tenant_id=tenant,
            source_id=source,
            analysis_fingerprint="t137-owned",
            producer_job_id=admitted.job_id,
            summary_data={"analysis_title": "Выбранный анализ"},
        )
        sibling = AIAnalytics(tenant_id=tenant, source_id=source, analysis_fingerprint="t137-other", summary_data={})
        db.add_all([analysis, sibling])
        await db.flush()
        key, other_key = analysis.id, sibling.id
    await _run(workspace, task, source, key, kind="analysis", admitted=admitted)
    url = f"/web/analytics/{key}"
    return_url = "/web/analytics?group_by=days&days=30"
    endpoint = f"/web/tasks/{task}/results/delete"
    async with AsyncClient(transport=ASGITransport(app=create_application()), base_url="http://testserver") as client:

        def login(user, tenant_id):
            client.cookies.clear()
            client.cookies.set("session", session_cookie(user, tenant_id), domain="testserver.local")

        login(workspace.user, tenant)
        page = await client.get(url, params={"days": "30", "return_to": return_url})
        assert page.status_code == 200
        nav = BeautifulSoup(page.text, "html.parser").select_one('nav[aria-label="Навигация анализа"]')
        assert nav.find("a", href=f"/web/tasks/{task}?edit=1") and nav.find("a", href=return_url)
        form = nav.find("form", action=endpoint)
        fields = {el["name"]: el["value"] for el in form.select("input[name]")}
        assert fields["kind"] == "analysis" and fields["item_id"] == str(key)
        assert (await client.post(endpoint, data={**fields, "_csrf": "invalid"})).status_code == 403
        assert (await client.post(endpoint, data={**fields, "confirm": "no"})).status_code == 400
        assert endpoint not in (await client.get(f"/web/analytics/{other_key}")).text
        login(workspace.other_user, tenant)
        assert endpoint not in (await client.get(url)).text
        login(workspace.user, workspace.tenants[1].id)
        assert endpoint not in (await client.get(url)).text
        login(workspace.user, tenant)

        async def membership(active):
            async with async_session_maker() as db, db.begin():
                await db.execute(
                    update(TenantUser)
                    .where(
                        TenantUser.tenant_id == tenant,
                        TenantUser.user_id == workspace.user.id,
                        TenantUser.channel == "web",
                    )
                    .values(is_active=active)
                )

        await membership(False)
        stale = await client.post(endpoint, data=fields)
        assert stale.status_code in {302, 303, 403, 404}
        async with async_session_maker() as db:
            assert await db.get(AIAnalytics, key)
        await membership(True)
        login(workspace.user, tenant)
        page = await client.get(url, params={"return_to": return_url})
        form = BeautifulSoup(page.text, "html.parser").find("form", action=endpoint)
        fields = {el["name"]: el["value"] for el in form.select("input[name]")}
        confirmed = await client.post(endpoint, data=fields)
        assert confirmed.status_code == 303 and confirmed.headers["location"] == return_url
        async with async_session_maker() as db:
            assert await db.get(AIAnalytics, key) is None
            assert (
                await db.get(AIAnalytics, other_key) and await db.get(CollectedItem, raw) and await db.get(Task, task)
            )
