"""Compare legacy entry points against canonical resolution on colliding IDs."""

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.agent.toolset import tasks, work_tasks
from app.api.v1.endpoints import tasks as schedules
from app.api.v2 import tasks as cards
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.models import AgentTask
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.legacy_migration import compatibility_writer
from app.web import task_routes, task_surface
from scripts.rehearse_task_fence import _check_target

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_colliding_agent_links_require_visible_alias(workspace):
    # Force sequence collisions only on a disposable socket-only cluster.
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("explicit schedule IDs require the private t12_drill cluster")
    async with async_session_maker() as db:
        await _check_target(db)
    app = FastAPI()
    app.include_router(task_surface.router, prefix="/web")
    app.include_router(task_routes.router, prefix="/web")
    with workspace.scope():
        native = await task_service.create(CreateTask(title="Unrelated private card"))
        unmapped = await task_service.create(CreateTask(title="Another unrelated card"))
        async with async_session_maker() as db, db.begin():
            mapped, orphan = [
                AgentTask(
                    id=card.id,
                    tenant_id=workspace.tenants[0].id,
                    name=f"Schedule {card.id}",
                    cron_expr="0 9 * * *",
                    job_type="collect",
                    is_active=False,
                )
                for card in (native, unmapped)
            ]
            db.add_all([mapped, orphan])
            await db.flush()
            mirror = await compatibility_writer.agent(db, mapped, owner_user_id=workspace.user.id)

        assert mirror.id not in (native.id, unmapped.id)
        page = await schedules.list_tasks(limit=1, offset=1, _user=workspace.user)
        assert [row.id for row in page] == [orphan.id]
        legacy = await tasks.task_list()
        assert [row["id"] for row in legacy] == [mapped.id, orphan.id]
        url = legacy[0]["task_url"]
        assert url == f"/web/tasks/legacy/agent/{mapped.id}"
        assert (await tasks.task_get(mapped.id))["task_url"] == url
        assert (await schedules.get_task_result(mapped.id, job_id=None, limit=1, _user=workspace.user))[
            "task_url"
        ] == url
        assert (await cards.resolve_legacy("agent", mapped.id))["task"].id == mirror.id
        assert (await work_tasks.work_task_resolve_legacy("agent", mapped.id))["task"]["id"] == mirror.id

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(url)
            assert response.status_code == 302 and response.headers["location"] == f"/web/tasks/{mirror.id}"
            assert "no-store" in response.headers["cache-control"]

            async def unavailable(row):
                response = await client.get(row["task_url"])
                assert response.status_code == 303 and response.headers["location"] == "/web/tasks"
                assert "no-store" in response.headers["cache-control"]
                with pytest.raises(HTTPException) as error:
                    await cards.resolve_legacy("agent", row["id"])
                assert error.value.status_code == 404
                assert (await work_tasks.work_task_resolve_legacy("agent", row["id"]))[
                    "code"
                ] == "work_task_unavailable"

            await unavailable(legacy[1])
            with workspace.scope(1):
                await unavailable(legacy[0])
            with permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")):
                await unavailable(legacy[0])
