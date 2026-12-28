"""Real PostgreSQL admission, scheduler, encrypted checkpoints and dashboard projection."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, literal_column, select, update
from sqlalchemy.dialects.postgresql import insert

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _notify_canonical_run
from app.models import Notification, Tenant, TenantUser, WorkspaceRole
from app.models.notifications.morning_brief import MorningBriefSettings
from app.models.planner import Task, TaskRun, TaskTrigger
from app.models.planner.task_run import TaskSearchBatch
from app.models.tenancy.service_plan import ServicePlanPolicy, UserServicePlan
from app.services.planner.canonical_tasks import task_service
from app.services.social.base import BaseClient
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_triggers import task_trigger_service
from app.services.task_search_batches import _cursor, action
from app.services.workspace.task_hub import run_history, run_status
from tests.jobs.test_p22_t165_schedule_db import _execute, _jobs, _notifications, _tick
from tests.jobs.test_p22_t166_batches_db import install_policy, provider
from tests.jobs.test_p22_t167_vk_phrase_db import launch

pytest_plugins = ("tests.jobs.test_p22_t167_vk_phrase_db",)
pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


async def test_skip_is_atomic_retires_notice_and_resumes_missed_schedule(search, workspace, monkeypatch):
    monkeypatch.setattr(settings, "SOCIAL_BATCH_SCANNED", 2)
    calls = provider(monkeypatch, search.start, 5)
    target = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=3)
    assert (await _tick(search, target))["enqueued"] == 1
    (run,) = await _jobs(search)
    assert await _execute(search, run) == "done" and calls == [(0, 2)]
    with search.scope():
        await _notify_canonical_run(NS(job_id=run.job_id, tenant_id=search.tenant, initiated_by_user_id=search.owner))
        view = (await run_status(search.task, run.id))["receipt"]["search"]
        assert view["skip"] and view["can_continue"] and view["pages"] == 1 and not view["expected"]
        async with async_session_maker() as db:
            assert not await db.scalar(
                select(Notification.id).where(Notification.dedup_key == f"task-run:{run.id}:outcome")
            )
    (notice,) = await _notifications(search, workspace.user)
    assert notice["run_id"] == run.id and notice["revision"] == search.revision
    assert notice["can_skip"] and notice["can_continue"] and notice["title"] == "Synthetic silent VK renewal"
    assert [notice] == await _notifications(search, workspace.user)
    assert not await _notifications(search, workspace.other_user, "viewer")
    with tenant_scope(search.tenant), permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")):
        with pytest.raises(PermissionError):
            await action(search.task, search.revision, run.id, "skip")
    with search.scope():
        with pytest.raises(ValueError, match="search_unavailable"):
            await action(search.task, search.revision + 1, run.id, "skip")
        responses = await asyncio.gather(
            *(action(search.task, search.revision, run.id, "skip") for _ in range(2)), return_exceptions=True
        )
        assert len([value for value in responses if value is None]) == 1
        assert len([value for value in responses if isinstance(value, ValueError)]) == 1
        with pytest.raises(ValueError, match="search_changed"):
            await action(search.task, search.revision, run.id, "continue")
        async with async_session_maker() as db:
            row = await db.get(TaskSearchBatch, run.id)
            assert row.status == "skipped" and _cursor(row) == {"skipped": True}
            assert row.snapshot["counts"]["saved"] == 2
            assert (await db.get(TaskRun, run.id)).result["coverage"] == "partial"
            trigger = await db.get(TaskTrigger, search.trigger)
            assert trigger.enabled and trigger.search_hold is None and trigger.search_from == target
            assert trigger.next_due_at > target
    assert not await _notifications(search, workspace.user)
    assert (await _tick(search))["enqueued"] == 1
    _, new = await _jobs(search)
    async with async_session_maker() as db:
        batch = await db.get(TaskSearchBatch, new.id)
        assert batch.parent_id is None and _cursor(batch)["from"] == target.isoformat()
    assert await _execute(search, new) == "done"
    assert not await _notifications(search, workspace.user)
    async with async_session_maker() as db:
        assert (await db.get(TaskTrigger, search.trigger)).search_from > target


async def test_new_revision_dismisses_old_window_and_denies_old_actions(search, workspace, monkeypatch):
    monkeypatch.setattr(settings, "SOCIAL_BATCH_SCANNED", 2)
    provider(monkeypatch, search.start, 5)
    assert (await _tick(search))["enqueued"] == 1
    (run,) = await _jobs(search)
    assert await _execute(search, run) == "done"
    assert len(await _notifications(search, workspace.user)) == 1
    with search.scope():
        task = await task_service.get(search.task)
        search.plan["steps"][0]["max_items"] = 4
        await execution_plan_service.publish(search.task, task.version, json.dumps(search.plan))
        assert not (await run_history(search.task))[0]["search"].get("skip")
        with pytest.raises(ValueError, match="search_unavailable"):
            await action(search.task, search.revision, run.id, "skip")
    assert not await _notifications(search, workspace.user)


@pytest.mark.parametrize("phrase", [False], indirect=True)
async def test_repeated_manual_resume_counts_only_new_saves_and_protects_cursor(phrase, monkeypatch):
    monkeypatch.setattr(settings, "SOCIAL_PAGE_SIZE", 2)
    calls = []
    tokens = [None, "private-token-2", "private-token-3"]

    async def http(_client, method, params, **kwargs):
        assert params["q"] == "ремонт" and kwargs["form_data"] and params["access_token"] == "test-access-1"
        if method != "newsfeed.search":
            assert method in ("users.search", "groups.search")
            return {"response": {"count": 0, "items": []}}
        assert "offset" not in params and params["count"] == 2
        index = len(calls)
        assert params.get("start_from") == tokens[index]
        calls.append(params.get("start_from"))
        rows = [
            dict(owner_id=-101, id=n, date=params["end_time"] - 1, text="ремонт") for n in ((1, 2), (2, 3), (4,))[index]
        ]
        response = dict(items=rows, count=len(rows), total_count=5, groups=[dict(id=101, is_closed=0)], profiles=[])
        if index < 2:
            response["next_from"] = tokens[index + 1]
        return {"response": response}

    monkeypatch.setattr(BaseClient, "_make_request", http)
    from app.web.task_surface import router

    app = FastAPI()
    app.include_router(router, prefix="/web")
    app.state.csrf_manager = NS(verify_token=lambda value: value == "synthetic")

    @app.middleware("http")
    async def web_scope(request, call_next):
        request.state.tenant_id = phrase.tenant
        return await call_next(request)

    run = await launch(phrase, 1)
    for i in range(3):
        assert await _execute(phrase, run) == "done"
        assert calls == tokens[: i + 1]
        with phrase.scope():
            history = await run_history(phrase.task)
            summary = history[0]["search"]
            live = (await run_status(phrase.task, run.run_id))["receipt"]["search"]
            assert summary == live and "private-token" not in str(live) and "ремонт" not in str(live)
            assert (summary["received"], summary["saved"]) == [(2, 2), (2, 1), (1, 1)][i]
            assert summary["pages"] == 1 and summary["expected"] == 1
            assert all(not item["search"].get("skip") for item in history[1:])
            if i:
                assert summary["window"]["saved"] == (3 if i == 1 else 4)
                assert summary["window"]["scanned"] == (4 if i == 1 else 5)
            if i == 2:
                assert summary["status"] == "complete" and not summary.get("can_continue")
                break
            assert summary["warning"] == 5 and summary["can_continue"] and summary["skip"]
            if i == 1:
                await action(phrase.task, phrase.ref.revision, run.run_id, "options", {"requests": 3})
            form = dict(
                _csrf="synthetic",
                workspace=phrase.tenant,
                actor=phrase.owner,
                revision=phrase.ref.revision,
                parent=run.run_id,
                command="continue",
            )
            url = f"/web/tasks/{phrase.task}/search-batch"
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://task.test", headers={"accept": "application/json"}
            ) as client:
                assert (await client.post(url, data=dict(form, _csrf="wrong"))).status_code == 403
                assert (await client.post(url, data=dict(form, actor=0))).status_code == 409
                assert (await client.post(url, data=dict(form, command=["skip", "continue"]))).status_code == 403
                response = await client.post(url, data=form)
                assert response.status_code == 200 and response.json()["ok"]
                run = NS(**response.json())
                assert run.status_url == f"/web/tasks/{phrase.task}/runs/{run.run_id}/status"
                assert (await client.post(url, data=form)).status_code == 409


@pytest.mark.parametrize("phrase", [False], indirect=True)
@pytest.mark.parametrize(
    "total,ids", [(None, (1, 2)), (None, (1,)), (12400, (1, 2)), (2, (1, 2)), (1, (1, 2)), (0, (1,))]
)
async def test_vk_page_without_cursor_is_not_a_total_or_resume_point(phrase, monkeypatch, total, ids):
    monkeypatch.setattr(settings, "SOCIAL_PAGE_SIZE", 2)
    calls = []

    async def http(_client, method, params, **kwargs):
        assert method == "newsfeed.search" and kwargs["form_data"] and "offset" not in params
        calls.append(method)
        rows = [dict(owner_id=-101, id=n, date=params["end_time"] - 1, text="ремонт") for n in ids]
        payload = dict(items=rows, count=len(rows), groups=[dict(id=101, is_closed=0)], profiles=[])
        if total is not None:
            payload.update(total_count=total)
        return {"response": payload}

    monkeypatch.setattr(BaseClient, "_make_request", http)
    run = await launch(phrase, 1)
    assert await _execute(phrase, run) == "done" and calls == ["newsfeed.search"]
    with phrase.scope():
        receipt = (await run_status(phrase.task, run.run_id))["receipt"]
        view = receipt["search"]
        assert view["status"] == "unknown" and not view["expected"] and view["pages"] == 1
        assert "Сузьте" in view["reason"] and not view["can_continue"] and view["skip"]
        with pytest.raises(ValueError, match="search_changed"):
            await action(phrase.task, phrase.ref.revision, run.run_id, "continue")
        await action(phrase.task, phrase.ref.revision, run.run_id, "skip")
        skipped = (await run_history(phrase.task))[0]["search"]
        assert skipped["status"] == "skipped" and "Остаток периода пропущен" in skipped["reason"]


@pytest.mark.parametrize("phrase", [False], indirect=True)
async def test_vk_shrinking_estimate_on_short_terminal_page_stays_unconfirmed(phrase, monkeypatch):
    monkeypatch.setattr(settings, "SOCIAL_PAGE_SIZE", 2)
    calls = []

    async def http(_client, method, params, **kwargs):
        assert method == "newsfeed.search" and kwargs["form_data"] and "offset" not in params
        index = len(calls)
        assert params.get("start_from") == (None, "next-page")[index]
        calls.append(method)
        rows = [dict(owner_id=-101, id=n, date=params["end_time"] - 1, text="ремонт") for n in ((1, 2), (2,))[index]]
        payload = dict(
            items=rows, count=len(rows), total_count=(5, 3)[index], groups=[dict(id=101, is_closed=0)], profiles=[]
        )
        if not index:
            payload["next_from"] = "next-page"
        return {"response": payload}

    monkeypatch.setattr(BaseClient, "_make_request", http)
    first = await launch(phrase, 1)
    assert await _execute(phrase, first) == "done"
    with phrase.scope():
        second = await action(phrase.task, phrase.ref.revision, first.run_id, "continue")
    assert await _execute(phrase, second) == "done"
    with phrase.scope():
        view = (await run_status(phrase.task, second.run_id))["receipt"]["search"]
        assert view["status"] == "unknown" and not view["expected"] and view["skip"] and not view["can_continue"]
        assert view["window"]["saved"] == 2 and view["window"]["scanned"] == 3


@pytest.mark.parametrize("error", [5, 7])
async def test_failed_search_notifies_only_if_its_recovery_hold_is_not_visible(search, workspace, monkeypatch, error):
    async def deny(_client, method, params, **kwargs):
        assert method == "wall.get" and kwargs["form_data"] and params["access_token"] == "test-access-1"
        return {"error": {"error_code": error, "error_msg": "synthetic denial"}}

    monkeypatch.setattr(BaseClient, "_make_request", deny)
    assert (await _tick(search))["enqueued"] == 1
    (run,) = await _jobs(search)
    assert await _execute(search, run) == "failed"
    assert await _notifications(search, workspace.user) == [
        {"task_id": search.task, "provider": "vk", "reconnect": error == 5}
    ]
    claim = NS(job_id=run.job_id, tenant_id=search.tenant, initiated_by_user_id=search.owner)
    outcome = select(Notification.id).where(Notification.dedup_key == f"task-run:{run.id}:outcome")
    with search.scope():
        await _notify_canonical_run(claim)
        async with async_session_maker() as db, db.begin():
            assert not await db.scalar(outcome)
            trigger = await db.get(TaskTrigger, search.trigger)
            # The same owner, task and revision with a different failed run is not proof of coverage.
            trigger.search_hold = {**trigger.search_hold, "run_id": run.id + 1}
        await _notify_canonical_run(claim)
        async with async_session_maker() as db:
            assert await db.scalar(outcome)


@pytest.mark.parametrize("block", ["capacity", "deadline", "rights", "disable"])
async def test_blocked_automatic_hold_is_visible_until_resume(search, workspace, monkeypatch, block):
    calls = provider(monkeypatch, search.start, 10)
    await install_policy(search.owner)
    try:
        monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", True)
        with search.scope():
            await action(search.task, search.revision, 0, "options", {"automatic": True, "daily": 8, "scanned": 2})
        assert (await _tick(search))["enqueued"] == 1
        (run,) = await _jobs(search)
        assert await _execute(search, run) == "done"
        assert not await _notifications(search, workspace.user)
        member = select(TenantUser).where(TenantUser.tenant_id == search.tenant, TenantUser.user_id == search.owner)
        async with async_session_maker() as db, db.begin():
            checkpoint = (await db.get(TaskSearchBatch, run.id)).cursor_encrypted
            if block == "capacity":
                policy = await db.get(ServicePlanPolicy, ("pro", 166))
                await db.execute(
                    insert(ServicePlanPolicy)
                    .values(
                        plan_code="pro",
                        policy_version=174,
                        module_grants=["*"],
                        daily_quotas={},
                        resource_limits={**Tenant.PLAN_LIMITS["pro"], "max_tasks": 1},
                        search_policy=policy.search_policy,
                    )
                    .on_conflict_do_nothing()
                )
                await db.execute(
                    update(UserServicePlan).where(UserServicePlan.user_id == search.owner).values(policy_version=174)
                )
                db.add(
                    MorningBriefSettings(
                        tenant_id=search.tenant,
                        user_id=search.owner,
                        enabled=True,
                        revision=1,
                        local_time="10:00",
                        timezone_name="UTC",
                        days=7,
                        inbox_consent=True,
                        next_due_at=datetime.now(timezone.utc) + timedelta(days=1),
                    )
                )
            elif block in ("deadline", "disable"):
                (await db.get(Task, search.task)).due_at = search.due + timedelta(days=1)
            else:
                owner = await db.scalar(member)
                original_role = owner.role_id
                owner.role_id = await db.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "viewer"))
        versions = []
        for _ in range(2):
            assert (await _tick(search))["enqueued"] == 0
            (notice,) = await _notifications(search, workspace.user, "viewer" if block == "rights" else "owner")
            assert notice["run_id"] == run.id and "автоматически" in notice["progress"].lower()
            assert not notice["can_continue"] and not notice["can_skip"]
            assert not await _notifications(search, workspace.other_user, "viewer")
            async with async_session_maker() as db:
                row = await db.get(TaskSearchBatch, run.id)
                assert row.cursor_encrypted == checkpoint and row.status == "automatic"
                assert row.snapshot.get("auto_blocked") == {"rights": "access", "disable": "deadline"}.get(block, block)
                assert not (await db.get(TaskTrigger, search.trigger)).enabled
                versions.append(
                    await db.scalar(
                        select(literal_column("xmin::text"))
                        .select_from(TaskSearchBatch)
                        .where(TaskSearchBatch.run_id == run.id)
                    )
                )
        assert versions[0] and versions[0] == versions[1]
        assert calls == [(0, 2)]
        if block == "disable":
            with search.scope():
                task = await task_service.get(search.task)
                await task_trigger_service.configure(
                    search.task, revision=search.revision, expected_version=task.version, enabled=False
                )
            assert (await _tick(search))["enqueued"] == 0
            assert not await _notifications(search, workspace.user)
            return
        async with async_session_maker() as db, db.begin():
            if block == "capacity":
                await db.execute(delete(MorningBriefSettings).where(MorningBriefSettings.tenant_id == search.tenant))
            elif block == "deadline":
                (await db.get(Task, search.task)).due_at = None
            else:
                (await db.scalar(member)).role_id = original_role
        assert (await _tick(search))["enqueued"] == 1
        assert not await _notifications(search, workspace.user)
        _, next_run = await _jobs(search)
        async with async_session_maker() as db:
            assert "auto_blocked" not in (await db.get(TaskSearchBatch, run.id)).snapshot
        assert await _execute(search, next_run) == "done"
        assert calls == [(0, 2), (2, 2)]
    finally:
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(UserServicePlan).where(UserServicePlan.user_id == search.owner))


async def test_disabling_plain_partial_schedule_dismisses_notice_but_preserves_history(search, workspace, monkeypatch):
    monkeypatch.setattr(settings, "SOCIAL_BATCH_SCANNED", 2)
    calls = provider(monkeypatch, search.start, 5)
    assert (await _tick(search))["enqueued"] == 1
    (run,) = await _jobs(search)
    assert await _execute(search, run) == "done"
    (notice,) = await _notifications(search, workspace.user)
    assert notice["run_id"] == run.id and notice["can_continue"] and notice["can_skip"]
    with search.scope():
        task = await task_service.get(search.task)
        await task_trigger_service.configure(
            search.task, revision=search.revision, expected_version=task.version, enabled=False
        )
        history = (await run_history(search.task))[0]["search"]
        assert history["status"] == "more" and history["saved"] == 2
        assert not history.get("can_continue") and not history.get("skip")
        with pytest.raises(ValueError, match="search_changed"):
            await action(search.task, search.revision, run.id, "continue")
    assert not await _notifications(search, workspace.user)
    assert (await _tick(search))["enqueued"] == 0 and calls == [(0, 2)]
