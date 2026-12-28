"""Canonical editor → admission → worker. VK HTTP and paid analysis are synthetic."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from starlette.datastructures import FormData

from app.core.database import async_session_maker
from app.models import AgentScenario
from app.models.identity.user_credential import UserCredential
from app.models.planner import TaskRun, TaskTrigger
from app.models.planner.task_run import TaskSearchBatch
from app.services.ai.analyzer import AIAnalyzer
from app.services.social.base import BaseClient
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_run_triggers import task_trigger_service
from app.services.task_search_batches import _cursor, action
from app.web.task_editor import social_plan
from tests.jobs.test_p22_t165_schedule_db import _execute, _jobs, _tick

pytest_plugins = ("tests.jobs.test_p22_t165_schedule_db",)
pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


@pytest.fixture
async def phrase(lane, monkeypatch, request):
    with lane.scope():
        async with async_session_maker() as db, db.begin():
            (await db.get(UserCredential, lane.other)).is_active = False
            pin = await db.get(UserCredential, lane.pin)
            methods = [*pin.meta["vk_method_grants"], "users.search", "groups.search", "newsfeed.search"]
            pin.meta = {
                **pin.meta,
                "user_id": 4312,
                "vk_method_grants": methods,
                "vk_method_scopes": {m: [] for m in methods},
            }
            scenario = AgentScenario(
                tenant_id=lane.tenant, name="Synthetic", content_types=["text"], base_prompt="Test"
            )
            db.add(scenario)
            await db.flush()
            sid = scenario.id
        async with async_session_maker() as db, db.begin():
            form = FormData(
                dict(
                    platform="vk",
                    queries="ремонт",
                    window_type="rolling",
                    rolling_days="1",
                    scenario_id=str(sid) if getattr(request, "param", True) else "",
                    collection_details_present="1",
                )
            )
            plan, (source,) = await social_plan(db, (lane.tenant, lane.owner, "owner"), form, task_id=lane.task)
        lane.plan = plan
        lane.ref = await execution_plan_service.publish(
            lane.task, lane.ref.task_version, json.dumps(plan), require_runnable=True
        )
    lane.calls, lane.analyzed = [], []
    lane.hits, lane.groups, lane.deny = True, False, False

    async def fake(_client, method, params, **kwargs):
        assert params["access_token"] == "test-access-1" and kwargs["form_data"]
        assert params["q"] == "ремонт"
        lane.calls.append((method, params.get("offset", 0)))
        if method == "newsfeed.search":
            posts = (
                [
                    dict(id=i, owner_id=-101, date=params["end_time"] - 1, text=text)
                    for i, text in [(1, "ремонт"), (2, "отдых")]
                ]
                if lane.hits
                else []
            )
            return {
                "response": dict(
                    items=posts,
                    count=len(posts),
                    total_count=len(posts),
                    groups=[dict(id=101, is_closed=0)],
                    profiles=[],
                )
            }
        assert method in ("groups.search", "users.search")
        if lane.deny:
            return {"error": {"error_code": 5, "error_msg": "synthetic"}}
        items = [dict(id=i, name=f"g{i}") for i in range(1, 21)] if method == "groups.search" and lane.groups else []
        return {"response": dict(items=items, count=len(items))}

    async def analyze(self, items, anchor, **kwargs):
        assert anchor.id == source["id"] and kwargs["agent_scenario"].id == sid
        lane.analyzed.append([item["external_id"] for item in items])
        return []

    monkeypatch.setattr(BaseClient, "_make_request", fake)
    monkeypatch.setattr(AIAnalyzer, "analyze_content", analyze)
    return lane


async def launch(case, cap):
    with case.scope():
        await action(case.task, case.ref.revision, 0, "options", {"requests": cap})
        return await task_run_service.admit_manual(case.task, expected_revision=case.ref.revision, request_key="manual")


@pytest.mark.parametrize("hits", [True, False])
async def test_manual_posts_before_directory_and_empty_resume(phrase, hits):
    phrase.hits = hits
    run = await launch(phrase, 2)
    assert await _execute(phrase, run) == "done"
    assert phrase.calls == [("newsfeed.search", 0), ("users.search", 0)]
    expected = [["-101_1"]] if hits else []
    assert phrase.analyzed == expected
    async with async_session_maker() as db:
        row = await db.get(TaskSearchBatch, run.run_id)
        assert row.status == "more"
        assert row.snapshot["counts"] == dict(
            requests=2, scanned=2 * int(hits), saved=int(hits), inputs=int(hits), comments=0
        )
        assert row.snapshot["confirmed"] == _cursor(row)["from"] < _cursor(row)["target"]
        task_run = await db.get(TaskRun, run.run_id)
        assert task_run.result["coverage"] == "partial"
        assert task_run.result["steps"]["collect"]["count"] == int(hits)
    with phrase.scope():
        await action(phrase.task, phrase.ref.revision, run.run_id, "continue")
    _, second = await _jobs(phrase)
    assert await _execute(phrase, second) == "done"
    assert phrase.calls[2:] == [("groups.search", 0)] and phrase.analyzed == expected
    async with async_session_maker() as db:
        assert (await db.get(TaskSearchBatch, second.id)).status == "complete"
        assert (await db.get(TaskRun, second.id)).result["coverage"] == "complete"


async def test_directory_offset_and_repeated_full_page_stay_partial(phrase):
    phrase.groups = True
    run = await launch(phrase, 3)
    assert await _execute(phrase, run) == "done"
    assert phrase.calls == [("newsfeed.search", 0), ("users.search", 0), ("groups.search", 0)]
    async with async_session_maker() as db:
        row = await db.get(TaskSearchBatch, run.run_id)
        assert row.status == "more" and row.snapshot["counts"]["requests"] == 3
        assert any(page["offset"] == 20 and len(page["ids"]) == 20 for page in _cursor(row)["discovery"].values())
    with phrase.scope():
        await action(phrase.task, phrase.ref.revision, run.run_id, "continue")
    _, second = await _jobs(phrase)
    assert await _execute(phrase, second) == "done"
    assert phrase.calls[3:] == [("groups.search", 20)]
    assert phrase.analyzed == [["-101_1"]]
    async with async_session_maker() as db:
        repeated = await db.get(TaskSearchBatch, second.id)
        assert repeated.status == "unknown"
        assert any(page["offset"] == 20 and len(page["ids"]) == 20 for page in _cursor(repeated)["discovery"].values())
        assert (await db.get(TaskRun, second.id)).result["coverage"] == "partial"


async def test_directory_auth_denial_stays_failure(phrase):
    phrase.deny = True
    run = await launch(phrase, 3)
    assert await _execute(phrase, run) == "failed"
    assert phrase.calls == [("newsfeed.search", 0), ("users.search", 0)] and not phrase.analyzed
    async with async_session_maker() as db:
        assert (await db.get(TaskSearchBatch, run.run_id)).status == "failure"


@pytest.mark.parametrize("phrase", [False], indirect=True)
async def test_collect_only_manual_cap_retains_the_filtered_post(phrase):
    run = await launch(phrase, 1)
    assert await _execute(phrase, run) == "done"
    assert phrase.calls == [("newsfeed.search", 0)] and not phrase.analyzed
    async with async_session_maker() as db:
        row = await db.get(TaskSearchBatch, run.run_id)
        assert row.status == "more"
        assert row.snapshot["counts"] == dict(requests=1, scanned=2, saved=1, inputs=0, comments=0)
        task_run = await db.get(TaskRun, run.run_id)
        assert task_run.result["coverage"] == "partial"
        assert task_run.result["steps"]["collect"]["count"] == 1


async def test_scheduled_directory_pause_does_not_advance_interval(phrase):
    phrase.groups = True
    phrase.plan["trigger"] = {"type": "schedule", "cron": "* * * * *", "timezone": "UTC"}
    with phrase.scope():
        ref = await execution_plan_service.publish(phrase.task, phrase.ref.task_version, json.dumps(phrase.plan))
        await action(phrase.task, ref.revision, 0, "options", {"requests": 3})
        trigger = await task_trigger_service.configure(
            phrase.task, revision=ref.revision, expected_version=ref.task_version, enabled=True
        )
    async with async_session_maker() as db, db.begin():
        stored = await db.get(TaskTrigger, trigger.trigger_id)
        stored.next_due_at = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)
    assert (await _tick(phrase))["enqueued"] == 1
    (run,) = await _jobs(phrase)
    async with async_session_maker() as db:
        original = (await db.get(TaskTrigger, trigger.trigger_id)).search_from
    assert await _execute(phrase, run) == "done"
    async with async_session_maker() as db:
        paused = await db.get(TaskTrigger, trigger.trigger_id)
        assert not paused.enabled and paused.search_hold["reason"] == "limit"
        assert original is not None and paused.search_from == original
        assert (await db.get(TaskRun, run.id)).result["coverage"] == "partial"
    assert (await _tick(phrase))["enqueued"] == 0
