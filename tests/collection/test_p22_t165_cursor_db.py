"""Real scheduled wall collection and dedup on isolated PostgreSQL."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import CollectedItem, Source
from app.services.execution_plan_contracts import ExecutionPlan
from app.services.social.base import BaseClient
from app.services.task_run_social import read_posts
from app.services.task_run_worker import TaskStepUnavailable

pytest_plugins = ("tests.jobs.test_p22_t140_vk_renewal_db",)
pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


async def test_cap_then_restart_does_not_jump_to_newest_wall_post(lane, monkeypatch):
    start = datetime(2025, 3, 1, tzinfo=timezone.utc)
    posts = [
        {"id": d, "owner_id": -101, "date": int((start + timedelta(days=d)).timestamp()), "text": f"post {d}"}
        for d in (6, 4, 2, 1)
    ]
    calls = []

    async def provider(_client, method, params, **options):
        assert method == "wall.get" and options["form_data"] is True and params["access_token"] == "test-access-1"
        assert params["count"] == 2 and params["offset"] in (0, 2)
        calls.append((params["start_time"], params["end_time"], params["offset"]))
        offset = params["offset"]
        # VK walls ignore dates. The client must page past newer rows.
        return {"response": {"count": len(posts), "items": posts[offset : offset + 2]}}

    monkeypatch.setattr(BaseClient, "_make_request", provider)
    monkeypatch.setattr(settings, "SOCIAL_PAGE_SIZE", 2)
    lane.plan["steps"][0]["window"] = {"type": "rolling", "days": 1}
    plan = ExecutionPlan.model_validate_json(json.dumps(lane.plan))
    resource = SimpleNamespace(actor_id=lane.owner, selection=plan.bindings[0].selection())
    async with async_session_maker() as db, db.begin():
        row = await db.get(Source, lane.source)
        row.last_checked = start + timedelta(days=30)
        row.params = {"incremental_mode": True, "_collection_cursors": {"foreign": {}}}

    async def launch(cursor, *, at=start + timedelta(days=8)):
        context = SimpleNamespace(
            tenant_id=lane.tenant,
            principal_id=lane.owner,
            plan=plan,
            job_id=None,
            scheduled_task_id=lane.task,
            effective_at=at,
            uncovered_at=cursor,
        )
        with lane.scope():
            async with async_session_maker() as db, db.begin():
                result = await read_posts(db, context, plan.steps[0], {}, (resource,))
                return result.output, result.coverage[-1]

    with pytest.raises(TaskStepUnavailable, match="^social_collection_limit$") as refused:
        await launch(start)
    assert (refused.value.provider, refused.value.connection_id) == ("vk", lane.pin)
    assert [offset for _, _, offset in calls] == [0, 2]
    assert len({(lower, upper) for lower, upper, _ in calls}) == 1
    async with async_session_maker() as db:
        assert await db.scalar(select(CollectedItem.id).where(CollectedItem.source_id == lane.source)) is None

    # Explicitly requested smaller reads still resume at the original boundary.
    split = start + timedelta(days=3, hours=12)
    early, marker = await launch(start, at=split)
    assert marker["status"] == "done" and datetime.fromisoformat(marker["covered_to"]) == split
    assert len(early) == 2 and calls[0][0] == start.timestamp()
    assert (await launch(start, at=split))[0] == early  # loss of worker checkpoint before durable progress
    late, marker = await launch(split)
    assert len(late) == 2 and marker["status"] == "done" and not set(map(tuple, early)) & set(map(tuple, late))
    posts.clear()
    empty, marker = await launch(start + timedelta(days=7))
    assert empty == [] and datetime.fromisoformat(marker["covered_to"]) == start + timedelta(days=8)
    async with async_session_maker() as db:
        rows = (await db.scalars(select(CollectedItem).where(CollectedItem.source_id == lane.source))).all()
        assert {row.external_id for row in rows} == {"-101_1", "-101_2", "-101_4", "-101_6"}
        source = await db.get(Source, lane.source)
        assert source.last_checked == start + timedelta(days=30)
        assert source.params == {"incremental_mode": True, "_collection_cursors": {"foreign": {}}}
