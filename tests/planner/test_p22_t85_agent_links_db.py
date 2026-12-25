"""Compare legacy entry points against canonical resolution on colliding IDs."""

from datetime import datetime, timezone

import httpx
import pytest
from fastapi import FastAPI

from app.agent.toolset import tasks, work_tasks
from app.api.v1.endpoints import tasks as schedules
from app.api.v2 import tasks as cards
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import get_current_user, permission_scope
from app.core.tenant_context import current_tenant_id
from app.models import AgentTask, Job
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.legacy_migration import compatibility_writer
from app.services.user.auth import get_authenticated_user
from app.web import task_routes, task_surface
from scripts.rehearse_task_fence import _check_target
from tests.shared import legacy_agent_writers
from tests.shared.legacy_schedules import schedule_rows
from tests.shared.legacy_task_edits import update_legacy_schedule

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _private_app():
    # Force sequence collisions only on a disposable socket-only cluster.
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("explicit schedule IDs require the private t12_drill cluster")
    async with async_session_maker() as db:
        await _check_target(db)
    app = FastAPI()

    # Supply authenticated identity only. Keep route grants and DB membership checks.
    @app.middleware("http")
    async def scoped_identity(request, call_next):
        request.state.api_user = get_current_user()
        request.state.tenant_id = current_tenant_id()
        return await call_next(request)

    app.dependency_overrides[get_authenticated_user] = get_current_user
    app.include_router(schedules.router, prefix="/api/v1/tasks")
    app.include_router(cards.router, prefix="/api/v2")
    app.include_router(task_surface.router, prefix="/web")
    app.include_router(task_routes.router, prefix="/web")
    return app


async def test_colliding_agent_links_require_visible_alias(workspace):
    app = await _private_app()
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
        legacy = await tasks.task_list()
        assert [row["id"] for row in legacy] == [mapped.id, orphan.id]
        url = legacy[0]["task_url"]
        assert url == f"/web/tasks/legacy/agent/{mapped.id}"
        assert (await tasks.task_get(mapped.id))["task_url"] == url
        assert (await work_tasks.work_task_resolve_legacy("agent", mapped.id))["task"]["id"] == mirror.id

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            page = await client.get("/api/v1/tasks?limit=1&offset=1")
            assert [row["id"] for row in page.json()] == [orphan.id]
            result = await client.get(f"/api/v1/tasks/{mapped.id}/result")
            assert result.json()["task_url"] == url
            alias = await client.get(f"/api/v2/tasks/legacy/agent/{mapped.id}")
            assert alias.json()["task"]["id"] == mirror.id
            response = await client.get(url)
            assert response.status_code == 302 and response.headers["location"] == f"/web/tasks/{mirror.id}"
            assert "no-store" in response.headers["cache-control"]

            embedded = await client.get(url + "?embedded=1&edit=1")
            assert embedded.headers["location"] == f"/web/tasks/{mirror.id}?embedded=1"

            async def unavailable(row):
                response = await client.get(row["task_url"])
                assert response.status_code == 303 and response.headers["location"] == "/web/tasks"
                assert "no-store" in response.headers["cache-control"]
                alias = await client.get(f"/api/v2/tasks/legacy/agent/{row['id']}")
                assert alias.status_code == 404
                assert (await work_tasks.work_task_resolve_legacy("agent", row["id"]))[
                    "code"
                ] == "work_task_unavailable"

            await unavailable(legacy[1])
            with workspace.scope(1):
                await unavailable(legacy[0])
            with permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")):
                assert (await client.get("/api/v1/tasks")).status_code == 403
                await unavailable(legacy[0])


async def test_mutations_and_results_stay_in_the_reviewed_namespace(workspace):
    app = await _private_app()
    with workspace.scope():
        card = await task_service.create(CreateTask(title="Unrelated card"))
        name = f"Schedule {card.id}"
        async with async_session_maker() as db, db.begin():
            schedule = AgentTask(
                id=card.id,
                tenant_id=workspace.tenants[0].id,
                name=name,
                cron_expr="0 9 * * *",
                job_type="collect",
                is_active=False,
            )
            db.add(schedule)
            await db.flush()
            mirror = await compatibility_writer.agent(db, schedule, owner_user_id=workspace.user.id)
            job = Job(
                tenant_id=schedule.tenant_id,
                agent_task_id=schedule.id,
                job_type="collect",
                status="done",
                run_at=datetime.now(timezone.utc),
                result={"collected": 3},
            )
            db.add(job)
            await db.flush()

        assert mirror.id != card.id
        old = f"/api/v1/tasks/{schedule.id}"
        new = f"/api/v2/tasks/{card.id}"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")):
                assert (await client.patch(old + "/pause?resume=true")).status_code == 403
                assert (await client.get(old + "/result")).status_code == 403
                assert (await client.delete(old)).status_code == 403
            assert not (await schedule_rows.get(id=schedule.id)).is_active
            stale = await client.patch(old + "/pause?resume=true")
            assert stale.status_code == 409 and stale.json()["detail"]["code"] == "legacy_write_retired"
            assert not (await schedule_rows.get(id=schedule.id)).is_active
            # Exercise the historical edit for reversal, independent of HTTP retirement.
            await update_legacy_schedule(schedule.id, is_active=True)
            assert (await schedule_rows.get(id=schedule.id)).is_active
            projected = await work_tasks.work_task_get(mirror.id)
            refusal = await work_tasks.work_task_pause(mirror.id, projected["version"], "Legacy schedule")
            assert refusal["code"] == "work_task_stale"
            assert (await schedule_rows.get(id=schedule.id)).is_active
            assert (await legacy_agent_writers.task_pause(name))["status"] == "paused"
            assert not (await schedule_rows.get(id=schedule.id)).is_active
            assert (await task_service.get(card.id)).version == card.version
            result = await tasks.task_result(schedule.id)
            assert result["job_id"] == job.id and result["job_status"] == "done"
            assert (await tasks.task_result(schedule.id, job_id=job.id)) == result
            assert result["task_url"] == f"/web/tasks/legacy/agent/{schedule.id}"
            assert (await client.get(old + "/result")).json() == result
            with workspace.scope(1):
                assert (await tasks.task_result(schedule.id))["code"] == "task_not_found"
                assert (await client.get(new + "/results")).status_code == 404

            preview = await work_tasks.work_task_delete_preview(card.id, "occurrence")
            pause = {"expected_version": card.version, "comment": "Review"}
            response = await client.post(new + "/pause", json=pause)
            assert response.status_code == 200 and response.json()["version"] == card.version + 1
            assert (await client.post(new + "/pause", json=pause)).status_code == 409
            assert (await work_tasks.work_task_pause(card.id, card.version, "Stale"))["code"] == "work_task_stale"
            stale = {"scope": "occurrence", "confirmation": preview["confirmation"]}
            assert (await client.post(new + "/delete", json=stale)).status_code == 409
            refreshed = await client.post(new + "/delete/preview", json={"scope": "occurrence"})
            token = refreshed.json()["confirmation"]
            assert "error" in await work_tasks.work_task_delete(mirror.id, "occurrence", token)
            assert "effects" in await work_tasks.work_task_delete(card.id, "occurrence", token)
            assert (await client.get(new)).status_code == 404
            assert (await client.get(old + "/result")).json() == result
            assert (await work_tasks.work_task_resolve_legacy("agent", schedule.id))["task"]["id"] == mirror.id
