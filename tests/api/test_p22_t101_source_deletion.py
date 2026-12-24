"""Production HTTP deletion under a selected membership and historical source links."""

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import async_session_maker
from app.main import create_application
from app.models import Source
from tests.shared.legacy_source_links import LegacySourceLinks, seed_source_links
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.web_session import access_token

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


def _headers(user, tenant):
    return {"Authorization": "Bearer " + access_token(user), "X-Tenant-Id": str(tenant)}


async def test_production_delete_keeps_active_then_last_paused_link(workspace, vk_sources):
    source, foreign = vk_sources
    tenant = workspace.tenants[0].id
    headers = _headers(workspace.user, tenant)
    links = LegacySourceLinks()
    with workspace.scope():
        task = await create_legacy_schedule(
            name="Historical reader", job_type="collect", cron_expr="@once", is_active=True
        )
        async with async_session_maker() as db, db.begin():
            await seed_source_links(db, task.id, [source])

    url = f"/api/v1/sources/{source}"
    async with AsyncClient(transport=ASGITransport(app=create_application()), base_url="http://testserver") as client:
        assert (await client.delete(url)).status_code == 401
        assert (await client.delete(url, headers=_headers(workspace.other_user, tenant))).status_code == 403
        assert (await client.delete(f"/api/v1/sources/{foreign}", headers=headers)).status_code == 404
        assert (await client.delete(url, headers=_headers(workspace.user, workspace.tenants[1].id))).status_code == 404

        for reason in ("source_in_active_task", "source_is_last_task_source"):
            if reason == "source_is_last_task_source":
                with workspace.scope():
                    assert not (await links.update_by_id(task.id, is_active=False)).is_active
            blocked = await client.delete(url, headers=headers)
            assert blocked.status_code == 409
            assert blocked.json()["detail"] == {"error": reason, "task_ids": [task.id]}
            assert (await client.get(url, headers=headers)).status_code == 200
            with workspace.scope():
                assert await links.get_sources(task.id) == [source]

        with workspace.scope():
            original = await Source.objects.get(id=source)
            sibling = await Source.objects.create(
                name="Remaining source",
                external_id="102",
                platform_id=original.platform_id,
                source_type=original.source_type,
                params={},
                is_active=True,
            )
            async with async_session_maker() as db, db.begin():
                await seed_source_links(db, task.id, [sibling.id])
        deleted = await client.delete(url, headers=headers)
        assert deleted.status_code == 204 and not deleted.content
        assert (await client.get(url, headers=headers)).status_code == 404
        assert (await client.get(f"/api/v1/sources/{sibling.id}", headers=headers)).status_code == 200
        with workspace.scope():
            assert await links.get_sources(task.id) == [sibling.id]
        with workspace.scope(1):
            assert await Source.objects.get(id=foreign) is not None


async def test_source_delete_outside_integer_range_is_missing(workspace, vk_sources):
    headers = _headers(workspace.user, workspace.tenants[0].id)
    transport = ASGITransport(app=create_application(), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.delete(f"/api/v1/sources/{2**70}", headers=headers)
        assert response.status_code == 404
        assert response.json()["detail"] == "Source not found"
        assert (await client.get(f"/api/v1/sources/{vk_sources[0]}", headers=headers)).status_code == 200
