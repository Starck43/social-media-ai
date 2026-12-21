"""Signed page -> existing one-analysis POST; requires a migrated disposable PostgreSQL schema."""

import json
from base64 import b64decode
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient
from itsdangerous import TimestampSigner
from sqlalchemy import update

from app.api.v2 import tasks as api
from app.core.config import settings
from app.core.database import async_session_maker
from app.main import create_application
from app.models import AIAnalytics, CollectedItem, Source, Task, TenantUser
from app.models.planner import TaskRun
from app.schemas.work_tasks import PlanPublication
from app.services.task_execution_plans import execution_plan_service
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
    topic = "План & ремонт / смета"
    async with async_session_maker() as db, db.begin():
        current_source = await db.get(Source, source)
        previous_source = Source(
            tenant_id=tenant,
            platform_id=current_source.platform_id,
            source_type=current_source.source_type,
            external_id="848448",
            name="Synthetic older source",
            params={},
            is_active=True,
        )
        db.add(previous_source)
        await db.flush()
        previous_source_id = previous_source.id

    task = await _task(workspace, previous_source_id, analysis=True)
    with workspace.scope():
        prior_run = await api.run_task(task, "t137-older", expected_revision=1)
    async with async_session_maker() as db, db.begin():
        older = AIAnalytics(
            tenant_id=tenant,
            source_id=previous_source_id,
            analysis_fingerprint="t137-older",
            producer_job_id=prior_run.job_id,
            summary_data={},
        )
        db.add(older)
        await db.flush()
        older_key = older.id
    await _run(workspace, task, previous_source_id, older_key, kind="analysis", admitted=prior_run)

    with workspace.scope():
        prior = await execution_plan_service.load_for_admission(task, 1)
        plan = prior.plan.model_dump(mode="json", exclude_none=True)
        plan["bindings"][0]["resource_id"] = source
        head = await api.get_task(task)
        published = await api.publish_plan(PlanPublication(plan=plan, expected_version=head.version), task)
        admitted = await api.run_task(task, "t137-offline", expected_revision=published.revision)
    raw = await _raw(tenant, source, suffix="kept", run_id=admitted.job_id)
    async with async_session_maker() as db, db.begin():
        analysis = AIAnalytics(
            tenant_id=tenant,
            source_id=source,
            analysis_fingerprint="t137-owned",
            producer_job_id=admitted.job_id,
            summary_data={"analysis_title": "Выбранный анализ", "main_topics": [topic]},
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
        bad_return = await client.post(
            endpoint,
            data={**fields, "item_id": str(other_key), "return_to": "///web/analytics/group?axis=days"},
        )
        assert bad_return.status_code == 303
        assert bad_return.headers["location"] == f"/web/tasks/{task}/results"

        async def previous_source_active(active):
            async with async_session_maker() as db, db.begin():
                await db.execute(update(Source).where(Source.id == previous_source_id).values(is_active=active))

        await previous_source_active(False)
        still_visible = await client.get(url, params={"return_to": return_url})
        nav = BeautifulSoup(still_visible.text, "html.parser").select_one('nav[aria-label="Навигация анализа"]')
        assert nav.find("a", href=f"/web/tasks/{task}?edit=1") and not nav.find("form", action=endpoint)
        assert (await client.post(endpoint, data=fields)).status_code == 403
        await previous_source_active(True)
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
        # The second active workspace wins the signed selection now. The canonical
        # task is opaque in that tenant, so the existing T58 route maps
        # PlannerUnavailable to 409; it does not treat stale authority as success.
        cookie = client.cookies.get("session", domain="testserver.local")
        session_data = json.loads(b64decode(TimestampSigner(settings.SECRET_KEY).unsign(cookie)))
        assert session_data["app_tenant_id"] == workspace.tenants[1].id
        assert stale.status_code == 409
        assert stale.json()["detail"] == "Результаты нельзя удалить. Дождитесь завершения запусков и обновите окно."
        async with async_session_maker() as db:
            assert await db.get(AIAnalytics, key) and await db.get(AIAnalytics, older_key)
            assert await db.get(CollectedItem, raw) and await db.get(Task, task)
            for receipt_id, analysis_id, source_id in (
                (admitted.run_id, key, source),
                (prior_run.run_id, older_key, previous_source_id),
            ):
                receipt = await db.get(TaskRun, receipt_id)
                assert receipt.status == "done"
                assert receipt.result["artifacts"]["step"] == [
                    {"kind": "analysis", "id": analysis_id, "source_ids": [source_id]}
                ]
        await membership(True)
        login(workspace.user, tenant)
        active_filters = {
            "axis": "themes",
            "value": topic,
            "group_by_period": "week",
            "days": "30",
            "return_to": return_url,
        }
        group = await client.get("/web/analytics/group", params=active_filters)
        assert group.status_code == 200
        link = BeautifulSoup(group.text, "html.parser").select_one(f'article[data-analysis-id="{key}"] a')["href"]
        group_return = parse_qs(urlsplit(link).query)["return_to"][0]
        assert urlsplit(group_return).path == "/web/analytics/group"
        assert parse_qs(urlsplit(group_return).query) == {name: [value] for name, value in active_filters.items()}
        page = await client.get(link)
        form = BeautifulSoup(page.text, "html.parser").find("form", action=endpoint)
        fields = {el["name"]: el["value"] for el in form.select("input[name]")}
        assert fields["return_to"] == group_return
        confirmed = await client.post(endpoint, data=fields)
        assert confirmed.status_code == 303 and confirmed.headers["location"] == group_return
        return_group = await client.get(confirmed.headers["location"])
        assert return_group.status_code == 200 and f'data-analysis-id="{key}"' not in return_group.text
        async with async_session_maker() as db:
            assert await db.get(AIAnalytics, key) is None
            assert (await db.get(AIAnalytics, older_key)).source_id == previous_source_id
            assert (
                await db.get(AIAnalytics, other_key) and await db.get(CollectedItem, raw) and await db.get(Task, task)
            )
