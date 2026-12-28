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
from app.models.planner import TaskTrigger
from app.models.planner.task_run import TaskSearchBatch
from app.models.tenancy.service_plan import SearchDailyUsage, ServicePlanPolicy, UserServicePlan
from app.services.social.base import BaseClient
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_search_batches import SEARCH_COUNTERS, _cursor, action, allowance, report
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
        with pytest.raises(ValueError, match="search_changed"):
            await action(search.task, search.revision, second.id, "continue")
        with pytest.raises(ValueError, match="search_waiting"):
            await task_run_service.admit_manual(search.task, expected_revision=search.revision, request_key="restart")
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
    from app.models import Job

    async with async_session_maker() as db, db.begin():
        deleted = await db.execute(delete(Job).where(Job.tenant_id == lane.tenant, Job.id == run.job_id))
        assert deleted.rowcount == 1
    with lane.scope():
        await action(lane.task, ref.revision, run.run_id, "continue")
    _, second = await _jobs(lane)
    async with async_session_maker() as db:
        first = await db.get(TaskSearchBatch, run.run_id)
        assert _cursor(first) == {"transferred_to": second.id}
        assert first.snapshot["counts"]["saved"] == 100 and "сохранено 100" in report(first)
        active = _cursor(await db.get(TaskSearchBatch, second.id))
        assert len(active["seen"]) == 100 and next(iter(active["feeds"].values()))["offset"] == 100
    assert await _execute(lane, second) == "done"
    assert calls[-2:] == [(100, 50), (150, 50)]
    async with async_session_maker() as db:
        active = _cursor(await db.get(TaskSearchBatch, second.id))
        assert len({tuple(key) for key in active["seen"]}) == 200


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

    await install_policy(search.owner)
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
            await db.execute(delete(SearchDailyUsage).where(SearchDailyUsage.holder_id == search.owner))


async def install_policy(owner):
    from sqlalchemy.dialects.postgresql import insert

    # Registered immutable synthetic versions in the disposable DB. Never delete plan history.
    async with async_session_maker() as db, db.begin():
        for version, limit in ((166, 110), (167, 1)):
            search_policy = dict(
                automatic=True, batch=dict.fromkeys(SEARCH_COUNTERS, 100), daily=dict.fromkeys(SEARCH_COUNTERS, limit)
            )
            await db.execute(
                insert(ServicePlanPolicy)
                .values(
                    plan_code="pro",
                    policy_version=version,
                    module_grants=["*"],
                    daily_quotas={},
                    resource_limits=Tenant.PLAN_LIMITS["pro"],
                    search_policy=search_policy,
                )
                .on_conflict_do_nothing()
            )
            assert (await db.get(ServicePlanPolicy, ("pro", version))).search_policy == search_policy
        db.add(UserServicePlan(user_id=owner, plan_code="pro", policy_version=166))


async def test_owner_opt_in_automatic_halts_at_lower_daily_spend(search, workspace, monkeypatch):
    calls = provider(monkeypatch, search.start, 10000)
    with search.scope(), pytest.raises(ValueError, match="search_automatic_denied"):
        await action(search.task, search.revision, 0, "options", {"automatic": True, "daily": 3})
    await install_policy(search.owner)
    try:
        monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", True)
        with search.scope():
            with pytest.raises(ValueError, match="search_automatic_denied"):
                await action(search.task, search.revision, 0, "options", {"automatic": True})
            await action(search.task, search.revision, 0, "options", {"automatic": True, "daily": 3, "scanned": 2})
        for tick in range(2):
            result = await _tick(search)
            assert result["enqueued"] == 1, (tick, result, calls)
            assert await _execute(search, (await _jobs(search))[-1]) == "done"
            assert await _notifications(search, workspace.user) == []
        assert (await _tick(search))["enqueued"] == 0
        assert calls == [(0, 2), (2, 1)]
        last = (await _jobs(search))[-1]
        with search.scope():
            with pytest.raises(ValueError, match="search_blocked"):
                await action(search.task, search.revision, last.id, "continue")
            with pytest.raises(ValueError, match="search_unavailable"):
                await action(search.task, search.revision - 1, last.id, "continue")
        async with async_session_maker() as db:
            row = await db.get(TaskSearchBatch, last.id)
            assert row.status == "daily"
            assert "сброс" in report(row)
        from app.services.planner.canonical_tasks import task_service
        from app.services.task_search_batches import _options

        with search.scope():
            task = await task_service.get(search.task)
            search.plan["steps"][0]["max_items"] = 10
            updated = await execution_plan_service.publish(search.task, task.version, json.dumps(search.plan))
            async with async_session_maker() as db:
                from app.models.planner import Task

                current = await db.get(Task, search.task)
                opts = await _options(db, current, updated.revision)
                assert opts["daily"] == 3 and opts["scanned"] == 2 and opts["automatic"] is False
                after = await allowance(db, current, updated.revision, search.owner, SimpleNamespace(steps=[]))
                assert after["status"] == "daily" and not after["automatic"]
    finally:
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(UserServicePlan).where(UserServicePlan.user_id == search.owner))


async def test_model_inputs_bounded_on_saved_high_volume(lane, monkeypatch):
    from app.services.ai.analyzer import AIAnalyzer
    from app.services.task_run_social import analyze_posts
    from app.services.task_search_batches import Batch, current_batch

    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    calls = provider(monkeypatch, start, 10000)
    lane.plan["steps"][0].update(window={"type": "rolling", "days": 2}, max_items=100)
    with lane.scope():
        ref = await execution_plan_service.publish(lane.task, lane.ref.task_version, json.dumps(lane.plan))
        run = await task_run_service.admit_manual(lane.task, expected_revision=ref.revision, request_key="inputs")
    assert await _execute(lane, run) == "done"
    assert calls == [(0, 50), (50, 50)]
    delivered = []

    async def analyze(self, items, source, **kwargs):
        assert source.id == lane.source and kwargs["billing_execution"]["job_id"] == run.job_id
        delivered.extend(item["external_id"] for item in items)
        return []

    monkeypatch.setattr(AIAnalyzer, "analyze_content", analyze)
    with lane.scope():
        async with async_session_maker() as db:
            row = await db.get(TaskSearchBatch, run.run_id)
            ids = list(await db.scalars(select(CollectedItem.id).where(CollectedItem.source_id == lane.source)))
            assert len(ids) == 100
            batch = Batch(row, row.snapshot["budget"])
            token = current_batch.set(batch)
            try:
                context = SimpleNamespace(
                    tenant_id=lane.tenant,
                    principal_id=lane.owner,
                    job_id=run.job_id,
                    methodology={"scenarios": {"1": {"name": "Fixture"}}},
                )
                step = SimpleNamespace(scenario_id=1, operation="social.analyze", parameters={})
                resource = SimpleNamespace(selection=SimpleNamespace(resource_id=lane.source))
                await analyze_posts(db, context, step, {"posts": [[(lane.source, i) for i in ids]]}, [resource])
                assert len(set(delivered)) == len(delivered) == batch.counts["inputs"] == 30
                assert batch.reason == "unknown"
            finally:
                current_batch.reset(token)


async def test_refused_downgrade_preserves_claim(search):
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from app.core.database import engine
    from tests.support.schema_guard import require_isolated_schema

    assert (await _tick(search))["enqueued"] == 1
    schema = require_isolated_schema()
    config = Config("alembic.ini")
    scripts = ScriptDirectory.from_config(config)
    revision = next(item for item in scripts.walk_revisions() if "p22t166_search_batches" in item.path)
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        version = connection.exec_driver_sql(
            f"SELECT version_num FROM {connection.dialect.identifier_preparer.quote_schema(schema)}.alembic_version"
        ).scalar_one()
        if version != revision.revision:
            pytest.skip("Requires isolated T166 head")
        with pytest.raises(RuntimeError, match="search_batch_inverse_refused"), connection.begin_nested():
            command.downgrade(config, revision.down_revision)
    assert len(await _jobs(search)) == 1


async def test_empty_and_rejected_raw_pages_consume_budget_and_late_changes_restart(search, monkeypatch):
    from app.services.workspace.task_hub import run_history

    calls = []
    monkeypatch.setattr(settings, "SOCIAL_BATCH_SCANNED", 2)

    async def wall(_client, method, params, **kwargs):
        assert method == "wall.get" and kwargs["form_data"] and params["count"] == 2
        calls.append(params["offset"])
        shifted = len(calls) > 1
        stamps = [search.start + timedelta(days=10)] * 2 + [search.start + timedelta(hours=1)]
        if shifted:
            stamps.insert(0, search.start + timedelta(hours=2))
        posts = [
            dict(owner_id=-101, id=100 - i, date=int(stamp.timestamp()), text="Нужен ремонт")
            for i, stamp in enumerate(stamps)
        ]
        return {"response": {"count": len(posts), "items": posts[params["offset"] : params["offset"] + 2]}}

    monkeypatch.setattr(BaseClient, "_make_request", wall)
    for number in range(3):
        assert (await _tick(search))["enqueued"] == 1
        last = (await _jobs(search))[-1]
        assert await _execute(search, last) == "done"
        with search.scope():
            history = await run_history(search.task)
            assert "просмотрено 2" in history[0]["search_report"]
            if number < 2:
                await action(search.task, search.revision, last.id, "continue")
    assert calls == [0, 2, 0]
    async with async_session_maker() as db:
        rows = list(await db.scalars(select(CollectedItem).where(CollectedItem.source_id == search.source)))
        assert [item.text for item in rows] == ["Нужен ремонт"]
        assert (await db.get(TaskTrigger, search.trigger)).search_from == search.start


async def test_request_cap_stops_retry_and_daily_guard_checks_before_request(search, monkeypatch):
    calls = []
    with search.scope():
        await action(search.task, search.revision, 0, "options", {"requests": 1})

    async def limited(_client, method, params, **kwargs):
        assert method == "wall.get" and kwargs["form_data"]
        calls.append(method)
        return {"error": {"error_code": 6}}

    monkeypatch.setattr(BaseClient, "_make_request", limited)
    assert (await _tick(search))["enqueued"] == 1
    (last,) = await _jobs(search)
    assert await _execute(search, last) == "failed"
    assert calls == ["wall.get"]
    async with async_session_maker() as db:
        row = await db.get(TaskSearchBatch, last.id)
        assert row.snapshot["counts"]["requests"] == 1 and row.snapshot["counts"]["scanned"] == 0
        assert row.status == "more"
    assert (await _tick(search))["enqueued"] == 0


async def test_missing_account_policy_never_falls_back_to_technical_defaults(search, monkeypatch):
    assert (await _tick(search))["enqueued"] == 1
    (last,) = await _jobs(search)
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", True)
    assert await _execute(search, last) == "failed"
    assert not search.reads
    async with async_session_maker() as db:
        row = await db.get(TaskSearchBatch, last.id)
        assert row.status == "policy" and not any(row.snapshot["counts"].values())


async def test_two_workers_and_unknown_attempt_keep_one_reservation(search, workspace):
    from app.models import Job
    from app.models.planner import Task
    from app.services.planner.canonical_tasks import task_service
    from app.services.task_run_worker import TaskRunStopped, _snapshot, project_job_status
    from app.services.task_search_batches import Batch, begin, finish, preview
    from app.types import ActionType

    assert (await _tick(search))["enqueued"] == 1
    (run,) = await _jobs(search)
    with search.scope():
        plan, _ = _snapshot(run)
        attempts = await asyncio.gather(begin(run, plan), begin(run, plan), return_exceptions=True)
        (winner,) = (a for a in attempts if isinstance(a, Batch))
        assert sum(isinstance(a, TaskRunStopped) for a in attempts) == 1
        async with async_session_maker() as db, db.begin():
            await db.scalar(select(Job).where(Job.id == run.job_id).with_for_update())
            await project_job_status(db, search.tenant, run.id, run.job_id, "unknown")
            await finish(db, run, winner)
        async with async_session_maker() as db:
            assert (await db.get(TaskSearchBatch, run.id)).status == "review"
            usage = await db.get(SearchDailyUsage, (search.owner, datetime.fromisoformat(winner.budget["day"]).date()))
            assert usage.usage[str(search.task)] == winner.budget["limits"]
            identity = await task_service._actor(db, ActionType.VIEW, member_channel="web")
            view = await preview(db, await db.get(Task, search.task), identity)
            assert view["review"] and view["blocked"] and view["can_configure"]
            assert not (view["runner"] or view["can_stop"] or view["waiting"])
            assert "итоговые счётчики не подтверждены" in view["report"] and "просмотрено 0" not in view["report"]
        for command in ("stop", "continue"):
            with pytest.raises(ValueError, match="search_changed"):
                await action(search.task, search.revision, run.id, command)
        with pytest.raises(ValueError, match="search_waiting"):
            await task_run_service.admit_manual(search.task, expected_revision=search.revision, request_key="no-replay")
    notices = await _notifications(search, workspace.user)
    assert notices[0]["progress"] == view["report"]
    assert (await _tick(search))["enqueued"] == 0 and not search.reads


async def test_vk_replies_resume_only_selected_parent_and_settle_once(lane, monkeypatch):
    from app.models.identity.user_credential import UserCredential
    from app.services.task_parameters import parse_collection_parameters

    async with async_session_maker() as db, db.begin():
        credential = await db.get(UserCredential, lane.pin)
        credential.meta = {
            **credential.meta,
            "vk_method_grants": [*credential.meta["vk_method_grants"], "wall.getComments", "newsfeed.search"],
            "vk_method_scopes": {**credential.meta["vk_method_scopes"], "wall.getComments": [], "newsfeed.search": []},
        }
    step = lane.plan["steps"][0]
    del step["max_items"]
    step["parameters"] = dict(
        window={"type": "rolling", "days": 2},
        collection=parse_collection_parameters(
            {"content_types": ["posts", "comments"], "queries": ["ремонт"], "limit": 10}
        ),
    )
    now = int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp())
    calls = []

    async def fake(_client, method, params, **kwargs):
        assert kwargs["form_data"]
        if method == "wall.get":
            posts = [
                dict(id=n, owner_id=-101, date=now, text=text, comments=dict(count=2))
                for n, text in ((1, "ремонт"), (2, "отдых"))
            ]
            return {"response": {"count": 2, "items": posts}}
        assert method == "wall.getComments" and params["post_id"] == 1 and params["count"] == 1
        offset = params["offset"]
        calls.append(offset)
        return {
            "response": {"count": 2, "items": [dict(id=101 + offset, from_id=55, date=now, text=f"ремонт {offset}")]}
        }

    monkeypatch.setattr(BaseClient, "_make_request", fake)
    with lane.scope():
        ref = await execution_plan_service.publish(lane.task, lane.ref.task_version, json.dumps(lane.plan))
        await action(lane.task, ref.revision, 0, "options", {"comments": 1})
        run = await task_run_service.admit_manual(lane.task, expected_revision=ref.revision, request_key="comments")
    assert await _execute(lane, run) == "done"
    async with async_session_maker() as db:
        first = await db.get(TaskSearchBatch, run.run_id)
        assert first.status == "unknown" and "не все комментарии" in report(first)
        assert first.snapshot["counts"] == dict(requests=2, scanned=2, saved=2, comments=1, inputs=0)
    with lane.scope():
        await action(lane.task, ref.revision, run.run_id, "continue")
    _, second = await _jobs(lane)
    assert await _execute(lane, second) == "done"
    assert calls == [0, 1]
    async with async_session_maker() as db:
        complete = await db.get(TaskSearchBatch, second.id)
        assert complete.status == "complete"
        assert _cursor(complete) == {"complete": True}
        assert complete.snapshot["counts"] == dict(requests=2, scanned=2, saved=1, comments=1, inputs=0)
        assert sorted(await db.scalars(select(CollectedItem.text).where(CollectedItem.source_id == lane.source))) == [
            "ремонт",
            "ремонт 0",
            "ремонт 1",
        ]


async def test_cancel_before_collection_allows_fresh_launch_but_cancelled_continuation_stays_stopped(
    search, monkeypatch
):
    calls = provider(monkeypatch, search.start, 100)
    monkeypatch.setattr(settings, "SOCIAL_BATCH_SCANNED", 2)
    with search.scope():
        first = await task_run_service.admit_manual(
            search.task, expected_revision=search.revision, request_key="unstarted"
        )
        await task_run_service.cancel_run(search.task, first.run_id)
    async with async_session_maker() as db:
        cancelled = await db.get(TaskSearchBatch, first.run_id)
        assert cancelled.status == "cancelled" and "до начала сбора" in report(cancelled)
        assert "budget" not in cancelled.snapshot and not calls
    assert (await _tick(search))["enqueued"] == 1
    _, started = await _jobs(search)
    assert await _execute(search, started) == "done"
    with search.scope():
        await action(search.task, search.revision, started.id, "continue")
    assert (await _tick(search))["enqueued"] == 1
    _, _, continuation = await _jobs(search)
    with search.scope():
        await task_run_service.cancel_run(search.task, continuation.id)
        with pytest.raises(ValueError, match="search_waiting"):
            await task_run_service.admit_manual(search.task, expected_revision=search.revision, request_key="fresh")
    assert (await _tick(search, datetime.now(timezone.utc) + timedelta(days=1)))["enqueued"] == 0
    async with async_session_maker() as db:
        stopped = await db.get(TaskSearchBatch, continuation.id)
        trigger = await db.get(TaskTrigger, search.trigger)
        assert stopped.status == "stopped" and stopped.parent_id == started.id
        assert len(_cursor(stopped)["seen"]) == 2
        assert _cursor(await db.get(TaskSearchBatch, started.id)) == {"transferred_to": continuation.id}
        assert "budget" not in stopped.snapshot and calls == [(0, 2)]
        assert not trigger.enabled and trigger.next_due_at is None and trigger.search_from == search.start
