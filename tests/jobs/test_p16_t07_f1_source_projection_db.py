"""Exercise provider read, staging, worker receipt and authorized Web progress together.

The provider transport and notification delivery are stubbed; PostgreSQL
writes, selection, execution and the progress template are the real paths.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs import dispatcher
from app.models import CollectedItem, Source, Tenant
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.social.vk_client import BaseClient
from app.services.task_execution_plans import execution_plan_service
from app.services.task_parameters import parse_collection_parameters
from tests.planner.test_p22_t41_task_pause_and_assignees_db import p22_t41_client
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


@pytest.fixture
async def projection_lane(workspace, vk_sources, monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    # The current preflight grants newsfeed.search for a phrase-filtered VK
    # plan even when this selected wall only calls wall.get at runtime.
    methods = [*settings.VK_SERVICE_METHOD_GRANTS, "newsfeed.search"]
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_GRANTS", methods)
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_SCOPES", {method: [] for method in methods})
    tenant = workspace.tenants[0].id
    source = vk_sources[0]
    async with async_session_maker() as db, db.begin():
        await db.execute(update(Tenant).where(Tenant.id == tenant).values(plan="pro"))
        await db.execute(update(Source).where(Source.id == source).values(external_id="-101"))

    collection = parse_collection_parameters({"limit": 10, "queries": ["orchard"]})
    plan = {
        "bindings": [
            {"name": "wall", "resource_id": source, "capability": "vk.posts.read", "vk_access": {"mode": "api"}}
        ],
        "steps": [
            {
                "name": "collect",
                "operation": "social.collect",
                "bindings": ["wall"],
                "parameters": {"collection": collection},
            }
        ],
    }
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic source projection"))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(plan))

    lane = SimpleNamespace(
        tenant=tenant,
        source=source,
        task=task.id,
        revision=ref.revision,
        scope=workspace.scope,
        provider_items=[],
        calls=[],
    )

    async def vk_http(_client, method, params, **kwargs):
        assert method == "wall.get"
        assert str(params["owner_id"]) == "-101"
        assert params["access_token"] == "synthetic-service-key"
        assert params["offset"] == 0 and kwargs.get("form_data") is True
        lane.calls.append(tuple(item["id"] for item in lane.provider_items))
        return {"response": {"count": len(lane.provider_items), "items": list(lane.provider_items)}}

    async def no_delivery(*args, **kwargs):
        return None

    monkeypatch.setattr(BaseClient, "_make_request", vk_http)
    monkeypatch.setattr(dispatcher, "_notify_canonical_run", no_delivery)
    return lane


def _post(post_id, text):
    return {
        "id": post_id,
        "owner_id": -101,
        "from_id": -101,
        "text": text,
        "date": int(datetime.now(timezone.utc).timestamp()),
    }


async def _launch(lane, client, key):
    with lane.scope():
        response = await client.post(
            f"/web/tasks/{lane.task}/run",
            data={"_csrf": "test-form-token", "expected_revision": str(lane.revision), "request_key": key},
            headers={"accept": "application/json"},
        )
    assert response.status_code == 200, response.text
    return response.json()


async def _dispatch(lane, admission):
    with tenant_scope(lane.tenant):
        job = await JobManager.claim_job(admission["job_id"])
        assert job is not None
        await dispatcher._execute_claimed(job)


async def _view(lane, client, admission):
    with lane.scope():
        response = await client.get(admission["status_url"])
    assert response.status_code == 200, response.text
    return response.json()


async def _persisted(lane, admission):
    async with async_session_maker() as db:
        run = await db.get(TaskRun, admission["run_id"])
        assert run is not None and run.job_id == admission["job_id"]
        posts = await db.scalars(
            select(CollectedItem.external_id).where(
                CollectedItem.tenant_id == lane.tenant, CollectedItem.source_id == lane.source
            )
        )
        return (run.result or {}).get("steps", {}).get("collect", {}), set(posts)


async def test_replayed_post_is_returned_but_not_newly_staged(projection_lane, p22_t41_client):
    lane = projection_lane
    old_post = _post(101, "orchard first")
    lane.provider_items = [old_post]
    first = await _launch(lane, p22_t41_client, "first")
    await _dispatch(lane, first)
    first_view = await _view(lane, p22_t41_client, first)
    assert first_view["status"] == "done" and first_view["terminal"]
    assert "Получено записей: 1 (новых: 1)" in first_view["html"]

    # Two selected posts (one already staged); the new off-topic item must not
    # inflate the result as if the provider's pre-selection new count were used.
    lane.provider_items = [_post(103, "weather"), _post(102, "orchard second"), old_post]
    second = await _launch(lane, p22_t41_client, "second")
    assert second["run_id"] != first["run_id"]
    await _dispatch(lane, second)
    collect, posts = await _persisted(lane, second)
    assert collect["status"] == "done" and collect["count"] == 2
    assert any(entry.get("staged_items") == 1 for entry in collect["sources"])
    assert posts == {"-101_101", "-101_102"}
    second_view = await _view(lane, p22_t41_client, second)
    assert second_view["status"] == "done" and second_view["terminal"]
    assert "Получено записей: 2 (новых: 1)" in second_view["html"]
    with lane.scope(1):
        denied = await p22_t41_client.get(second["status_url"])
    assert denied.status_code in {403, 404}
    assert "Получено записей" not in denied.text
    assert lane.calls == [(101,), (103, 102, 101)]


async def test_empty_provider_result_is_a_measured_zero(projection_lane, p22_t41_client):
    lane = projection_lane
    admission = await _launch(lane, p22_t41_client, "empty")
    await _dispatch(lane, admission)
    collect, posts = await _persisted(lane, admission)
    view = await _view(lane, p22_t41_client, admission)
    assert view["status"] == "done" and view["terminal"]
    assert collect["count"] == 0
    assert any(entry.get("staged_items") == 0 for entry in collect["sources"])
    assert "Получено записей: 0 (новых: 0)" in view["html"]
    assert posts == set() and lane.calls == [()]


async def test_revoked_source_does_not_render_successful_empty_coverage(projection_lane, p22_t41_client):
    lane = projection_lane
    admission = await _launch(lane, p22_t41_client, "revoked-before-read")
    async with async_session_maker() as db, db.begin():
        await db.execute(update(Source).where(Source.id == lane.source).values(is_active=False))
    await _dispatch(lane, admission)
    view = await _view(lane, p22_t41_client, admission)
    collect, posts = await _persisted(lane, admission)
    assert view["status"] == "failed" and view["terminal"]
    assert "Получено записей: 0" not in view["html"]
    assert collect.get("status") != "done" and not posts and not lane.calls
