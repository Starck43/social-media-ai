"""Isolated scheduler/worker, admission and holder-day evidence. VK HTTP only is synthetic."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select, update

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import CollectedItem, Tenant
from app.models.planner import Task, TaskTrigger
from app.models.planner.task_run import TaskSearchBatch
from app.models.tenancy.service_plan import SearchDailyUsage, ServicePlanPolicy, UserServicePlan
from app.services.social.base import BaseClient
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_search_batches import SEARCH_COUNTERS, action, allowance, report
from app.services.tenancy.service_plan_policy import ServicePlanPolicyError
from tests.jobs.test_p22_t165_schedule_db import _execute, _jobs, _notifications, _oauth, _tick

pytest_plugins = ("tests.jobs.test_p22_t165_schedule_db",)
pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


def provider(monkeypatch, start, volume):
    calls = []
    posts = [
        {"id": d, "owner_id": -101, "date": int((start + timedelta(seconds=1)).timestamp()), "text": f"post {d}"}
        for d in range(volume, 0, -1)
    ]

    async def fake(_client, method, params, **kwargs):
        assert method == "wall.get" and kwargs["form_data"] and params["access_token"].startswith("test-")
        offset, size = params["offset"], params["count"]
        calls.append((offset, size))
        return {"response": {"count": len(posts), "items": posts[offset : offset + size]}}

    monkeypatch.setattr(BaseClient, "_make_request", fake)
    return calls


async def test_first_slice_manual_confirmation_replay_and_stop(search, workspace, monkeypatch):
    calls = provider(monkeypatch, search.start, 10000)
    monkeypatch.setattr(settings, "SOCIAL_BATCH_SCANNED", 2)
    assert (await _tick(search))["enqueued"] == 1
    (run,) = await _jobs(search)
    assert await _execute(search, run) == "done"
    assert calls == [(0, 2)]
    async with async_session_maker() as db:
        row = await db.get(TaskSearchBatch, run.id)
        assert row.status == "more" and row.snapshot["counts"] == dict(
            requests=1, scanned=2, saved=2, comments=0, inputs=0
        )
        trigger = await db.get(TaskTrigger, search.trigger)
        assert trigger.search_from == search.start and not trigger.enabled
    notices = await _notifications(search, workspace.user)
    assert "просмотрено 2" in notices[0]["progress"]
    await _oauth(search, monkeypatch)
    for _ in range(3):
        assert (await _tick(search))["enqueued"] == 0
    with search.scope():
        with pytest.raises(ValueError, match="search_waiting"):
            await task_run_service.admit_manual(search.task, expected_revision=search.revision, request_key="ordinary")
        results = await asyncio.gather(
            *(action(search.task, search.revision, run.id, "continue") for _ in range(2)), return_exceptions=True
        )
        assert sum(item is None for item in results) == 1
        assert sum(isinstance(item, ValueError) for item in results) == 1
    assert (await _tick(search))["enqueued"] == 1
    _, second = await _jobs(search)
    assert await _execute(search, second) == "done"
    assert calls == [(0, 2), (2, 2)]
    with search.scope():
        await action(search.task, search.revision, second.id, "stop")
    assert (await _tick(search))["enqueued"] == 0
    async with async_session_maker() as db:
        row = await db.get(TaskSearchBatch, second.id)
        assert row.parent_id == run.id and "Сбор остановлен" in report(row)
        assert (
            len(list(await db.scalars(select(CollectedItem.id).where(CollectedItem.source_id == search.source)))) == 4
        )


async def test_manual_ordinary_high_volume(lane, monkeypatch):
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    calls = provider(monkeypatch, start, 10000)
    lane.plan["steps"][0].update(window={"type": "rolling", "days": 2}, max_items=100)
    with lane.scope():
        ref = await execution_plan_service.publish(lane.task, lane.ref.task_version, json.dumps(lane.plan))
        run = await task_run_service.admit_manual(lane.task, expected_revision=ref.revision, request_key="start")
    assert await _execute(lane, run) == "done"
    assert calls == [(0, 50), (50, 50)]
    async with async_session_maker() as db:
        row = await db.get(TaskSearchBatch, run.run_id)
        assert row.status == "more" and row.snapshot["counts"] == dict(
            requests=2, scanned=100, saved=100, inputs=0, comments=0
        )
    with lane.scope():
        await action(lane.task, ref.revision, run.run_id, "continue")
    _, second = await _jobs(lane)
    assert await _execute(lane, second) == "done"
    assert calls[-2:] == [(100, 50), (150, 50)]


async def test_sponsor_atomic_across_workspaces_midnight_downgrade_and_missing_policy(search, workspace, monkeypatch):
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", True)
    now = datetime(2031, 3, 9, 23, 59, tzinfo=timezone.utc)
    plan = SimpleNamespace(steps=[])
    tasks = [
        SimpleNamespace(id=search.task + i, owner_user_id=search.owner, tenant_id=t.id)
        for i, t in enumerate(workspace.tenants[:2])
    ]
    assert len(tasks) == 2

    async def reserve(task, when=now):
        async with async_session_maker() as db, db.begin():
            return await allowance(db, task, search.revision, search.owner, plan, reserve=True, now=when)

    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(Tenant).where(Tenant.id.in_([t.tenant_id for t in tasks])).values(plan_holder_user_id=search.owner)
        )
        for version, limit in ((166, 110), (167, 1)):
            db.add(
                ServicePlanPolicy(
                    plan_code="pro",
                    policy_version=version,
                    module_grants=["*"],
                    daily_quotas={},
                    resource_limits=Tenant.PLAN_LIMITS["pro"],
                    search_policy=dict(
                        automatic=True,
                        batch=dict.fromkeys(SEARCH_COUNTERS, 100),
                        daily=dict.fromkeys(SEARCH_COUNTERS, limit),
                    ),
                )
            )
        await db.flush()
        db.add(UserServicePlan(user_id=search.owner, plan_code="pro", policy_version=166))
    try:
        first, second = await asyncio.gather(*(reserve(task) for task in tasks))
        assert sorted([first["limits"]["scanned"], second["limits"]["scanned"]]) == [10, 100]
        assert (await reserve(tasks[0]))["status"] == "daily"
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(UserServicePlan).where(UserServicePlan.user_id == search.owner).values(policy_version=167)
            )
        assert (await reserve(tasks[0]))["status"] == "daily"
        assert (await reserve(tasks[0], now + timedelta(minutes=1)))["limits"]["scanned"] == 1
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(UserServicePlan).where(UserServicePlan.user_id == search.owner).values(is_active=False)
            )
        with pytest.raises(ServicePlanPolicyError):
            await reserve(tasks[0])
    finally:
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(UserServicePlan).where(UserServicePlan.user_id == search.owner))
            await db.execute(
                delete(ServicePlanPolicy).where(
                    ServicePlanPolicy.plan_code == "pro", ServicePlanPolicy.policy_version.in_((166, 167))
                )
            )
            await db.execute(delete(SearchDailyUsage).where(SearchDailyUsage.holder_id == search.owner))
