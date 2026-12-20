"""Disposable, genuinely migrated PostgreSQL only. No provider requests or production records."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.pii import encrypt_pii
from app.core.tenant_context import current_tenant_id, tenant_scope
from app.models import CollectedItem, Job, ModelType, Source, Tenant, TenantUser, User
from app.models.planner import TaskPlanRevision, TaskRun, TaskTrigger, today_result_reads, today_task_dispositions
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_run_admission import CANONICAL_JOB_TYPE
from app.services.workspace import today_feed as feed
from tests.support.schema_guard import require_isolated_schema
from tests.tasks.test_p22_t71_web_contracts import web_plan

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


def _request(user, selected):
    return SimpleNamespace(
        state=SimpleNamespace(web_user=user, tenant_id=selected), session={"app_tenant_id": selected}
    )


async def _task(workspace, index, name, *, user=None, private=False):
    tenant = workspace.tenants[index]
    actor = user or workspace.user
    with tenant_scope(tenant.id), permission_scope(actor, member_grants=workspace_grants("owner")):
        task = await task_service.create(CreateTask(title=name, visibility="private" if private else "workspace"))
        return SimpleNamespace(id=task.id, title=task.title, tenant_id=tenant.id)


async def _record(task, user, *, completions, admitted=None, plan=None, refs=None, scheduled=False, status="done"):
    """Persist already-computed synthetic inputs/outputs; no execution or transport."""
    now = datetime.now(timezone.utc)
    admitted = admitted or now - timedelta(days=35)
    snapshot = encrypt_pii(json.dumps({"plan": plan or web_plan(), "resources": []}))
    async with async_session_maker() as db, db.begin():
        if await db.get(TaskPlanRevision, (task.tenant_id, task.id, 1)) is None:
            db.add(
                TaskPlanRevision(
                    tenant_id=task.tenant_id,
                    task_id=task.id,
                    revision=1,
                    scheduled_principal_id=user.id,
                    definition_encrypted=snapshot,
                )
            )
            await db.flush()
        trigger_id = None
        if scheduled:
            trigger = TaskTrigger(
                tenant_id=task.tenant_id,
                task_id=task.id,
                revision=1,
                principal_id=user.id,
                cron_expression="0 9 * * *",
                timezone_name="UTC",
                enabled=False,
            )
            db.add(trigger)
            await db.flush()
            trigger_id = trigger.id
        run = TaskRun(
            tenant_id=task.tenant_id,
            task_id=task.id,
            revision=1,
            trigger_id=trigger_id,
            occurrence_at=admitted if scheduled else None,
            manual_actor_id=None if scheduled else user.id,
            request_key=None if scheduled else uuid4().hex,
            fingerprint=uuid4().hex,
            principal_id=user.id,
            status=status,
            effective_at=admitted,
            admitted_inputs_encrypted=snapshot,
            result={
                "artifacts": {
                    "result": (
                        refs
                        if refs is not None
                        else [{"kind": "web_analysis", "summary": "Synthetic material, not exposed as raw payload"}]
                    )
                }
            },
        )
        db.add(run)
        await db.flush()
        for i, (job_state, payload_state, when) in enumerate(completions):
            job = Job(
                tenant_id=task.tenant_id,
                task_run_id=run.id,
                job_type=CANONICAL_JOB_TYPE,
                status=job_state,
                run_at=admitted,
                finished_at=when,
                result={"status": payload_state},
            )
            db.add(job)
            await db.flush()
            if i == 0:
                run.job_id = job.id
        return run.id


def _ids(result):
    return [item["run_id"] for item in result["items"]]


async def test_two_memberships_two_actors_seen_snooze_and_current_revocation(workspace):
    require_isolated_schema()
    mine, other = workspace.user, workspace.other_user
    first, second = workspace.tenants
    tag = "not-a-member-" + uuid4().hex
    async with async_session_maker() as db, db.begin():
        hidden = Tenant(name=tag, slug=tag, plan_holder_user_id=other.id)
        db.add(hidden)
        await db.flush()
        owner_role = await db.scalar(
            select(TenantUser.role_id).where(TenantUser.tenant_id == first.id, TenantUser.user_id == mine.id)
        )
        db.add(
            TenantUser(
                tenant_id=hidden.id,
                user_id=other.id,
                role_id=owner_role,
                is_active=True,
                external_user_id=str(other.id),
                channel="web",
            )
        )
    workspace.tenants.append(hidden)  # shared fixture cleans up every created tenant
    a = await _task(workspace, 0, "Synthetic task A")
    b = await _task(workspace, 1, "Synthetic task B")
    c = await _task(workspace, 2, "Secret title in third workspace", user=other)
    now = datetime.now(timezone.utc) - timedelta(minutes=3)
    done = [("done", "done", now)]
    r1 = await _record(a, mine, completions=done)
    r2 = await _record(b, mine, completions=done, scheduled=True)
    foreign = await _record(c, other, completions=done)
    req = _request(mine, first.id)
    with workspace.scope():
        result = await feed.personal_fresh_feed(req)
        assert result["status"] == "ok" and set(_ids(result)) == {r1, r2}
        rows = {r["run_id"]: r for r in result["items"]}
        assert rows[r1]["href"] == f"/web/tasks/{a.id}/results"
        assert rows[r2]["href"] is None and rows[r2]["workspace_label"] == second.name
        assert rows[r2]["origin_label"] == "По расписанию"
        assert c.title not in repr(result) and tag not in repr(result)
        assert not result["has_older"] and _ids(await feed.personal_fresh_feed(req)) == _ids(result)
        assert not await feed.mark_result_seen(req, hidden.id, foreign)
        assert not await feed.mark_result_seen(req, first.id, 2_000_000_000)
        assert not await feed.mark_result_seen(req, second.id, r1)
        assert await feed.mark_result_seen(req, first.id, r1) and await feed.mark_result_seen(req, first.id, r1)
        assert _ids(await feed.personal_fresh_feed(req)) == [r2]
        assert req.session == {"app_tenant_id": first.id} and current_tenant_id() == first.id
    async with async_session_maker() as db, db.begin():
        assert (
            await db.scalar(
                select(func.count()).select_from(today_result_reads).where(today_result_reads.c.user_id == mine.id)
            )
            == 1
        )
        await db.execute(
            today_task_dispositions.insert().values(
                tenant_id=first.id, user_id=mine.id, task_id=a.id, snoozed_until=now + timedelta(hours=8)
            )
        )
    new = await _record(a, mine, completions=[("done", "done", now + timedelta(seconds=2))])
    with workspace.scope():
        assert set(_ids(await feed.personal_fresh_feed(req))) == {new, r2}
    with tenant_scope(first.id), permission_scope(other, member_grants=workspace_grants("viewer")):
        assert set(_ids(await feed.personal_fresh_feed(_request(other, first.id)))) == {r1, new, foreign}
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(TenantUser)
            .where(TenantUser.tenant_id == second.id, TenantUser.user_id == mine.id)
            .values(is_active=False)
        )
    with workspace.scope():
        assert _ids(await feed.personal_fresh_feed(req)) == [new]
        assert not await feed.mark_result_seen(req, second.id, r2)


async def test_window_is_first_proven_success_not_admission_retry_or_touch(workspace):
    require_isolated_schema()
    mine = workspace.user
    task = await _task(workspace, 0, "Windows")
    now = datetime.now(timezone.utc) - timedelta(minutes=2)
    old = now - timedelta(days=4)
    ancient = now - timedelta(days=34)
    # The first failed job is not the successful retry. A subsequent replay of an
    # already-completed run cannot promote an old answer into the 24-hour window.
    fresh = await _record(task, mine, completions=[("failed", "failed", old), ("done", "done", now)])
    older = await _record(task, mine, completions=[("done", "done", old), ("done", "done", now)])
    await _record(task, mine, completions=[("done", "done", ancient)])
    for job_state, payload_state, run_state, refs in [
        ("failed", "failed", "done", None),
        ("done", "previewed", "done", None),
        ("done", "done", "failed", None),
        ("done", "done", "done", []),
        ("done", "done", "done", [{"kind": "web_coverage", "count": 42}]),
    ]:
        await _record(task, mine, completions=[(job_state, payload_state, now)], refs=refs, status=run_state)
    req = _request(mine, workspace.tenants[0].id)
    with workspace.scope():
        data = await feed.personal_fresh_feed(req)
        assert _ids(data) == [fresh] and data["items"][0]["finished_at"] == now
        assert data["has_older"] and _ids(await feed.personal_fresh_feed(req, older=True)) == [older]
        assert await feed.mark_result_seen(req, req.state.tenant_id, older)
        assert not (await feed.personal_fresh_feed(req))["has_older"]


async def test_source_revocation_hides_old_and_new_without_leaking_a_count(workspace, vk_sources):
    require_isolated_schema()
    mine = workspace.user
    tenant = workspace.tenants[0].id
    task = await _task(workspace, 0, "Only material depends on revoked source")
    source = vk_sources[0]
    plan = {
        "bindings": [
            {"name": "vk", "capability": "vk.posts.read", "resource_id": source, "vk_access": {"mode": "api"}}
        ],
        "steps": [{"name": "cached", "operation": "social.cached", "bindings": ["vk"]}],
    }
    async with async_session_maker() as db, db.begin():
        entry = CollectedItem(tenant_id=tenant, source_id=source, content_hash="synthetic")
        db.add(entry)
        await db.flush()
        item_id = entry.id
    refs = [{"kind": "collected", "id": item_id, "source_ids": [source]}]
    done = [("done", "done", datetime.now(timezone.utc) - timedelta(minutes=1))]
    already_seen = await _record(task, mine, completions=done, plan=plan, refs=refs)
    still_unread = await _record(task, mine, completions=done, plan=plan, refs=refs)
    req = _request(mine, tenant)
    with workspace.scope():
        assert set(_ids(await feed.personal_fresh_feed(req))) == {already_seen, still_unread}
        assert await feed.mark_result_seen(req, tenant, already_seen)
    async with async_session_maker() as db, db.begin():
        await db.execute(update(Source).where(Source.id == source, Source.tenant_id == tenant).values(is_active=False))
    with workspace.scope():
        data = await feed.personal_fresh_feed(req)
        assert data["status"] == "ok" and not data["items"] and not data["has_older"]
        assert task.title not in repr(data)
        assert not await feed.mark_result_seen(req, tenant, already_seen)
        assert not await feed.mark_result_seen(req, tenant, still_unread)
    async with async_session_maker() as db:
        assert (
            await db.scalar(
                select(func.count()).select_from(today_result_reads).where(today_result_reads.c.user_id == mine.id)
            )
            == 1
        )


async def test_storage_outage_is_never_misreported_as_seen_or_empty_success(workspace, monkeypatch):
    def unavailable():
        raise SQLAlchemyError("synthetic storage failure")

    monkeypatch.setattr(feed, "async_session_maker", unavailable)
    req = _request(workspace.user, workspace.tenants[0].id)
    with workspace.scope():
        assert (await feed.personal_fresh_feed(req))["status"] == "unavailable"
        with pytest.raises(SQLAlchemyError):
            await feed.mark_result_seen(req, req.state.tenant_id, 42)


async def test_disabled_actor_and_private_resource_catalog(workspace):
    require_isolated_schema()
    actor = workspace.user
    tenant = workspace.tenants[0].id
    req = _request(actor, tenant)
    task = await _task(workspace, 0, "Private material", private=True)
    run = await _record(task, actor, completions=[("done", "done", datetime.now(timezone.utc) - timedelta(minutes=1))])
    with tenant_scope(tenant), permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")):
        denied = _request(workspace.other_user, tenant)
        assert run not in _ids(await feed.personal_fresh_feed(denied))
        assert not await feed.mark_result_seen(denied, tenant, run)
    with workspace.scope():
        assert await feed.mark_result_seen(req, tenant, run)
    async with async_session_maker() as db, db.begin():
        assert not await db.scalar(
            select(ModelType.id).where(ModelType.table_name.in_(("today_result_reads", "today_task_dispositions")))
        )
        await db.execute(update(User).where(User.id == actor.id).values(is_active=False))
    with workspace.scope():
        assert not _ids(await feed.personal_fresh_feed(req))
        assert not await feed.mark_result_seen(req, tenant, run)
