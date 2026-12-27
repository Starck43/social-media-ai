"""Real scheduler, claims, provider denial, OAuth login, inbox and recovery on disposable PostgreSQL."""

import asyncio
import json
from datetime import datetime, time, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs import dispatcher
from app.models import CollectedItem, Job
from app.models.identity.user_credential import UserCredential
from app.models.managers.job_manager import JobManager
from app.models.planner import Task, TaskRun, TaskTrigger
from app.services.planner.canonical_tasks import task_service
from app.services.social import vk_oauth
from app.services.social.vk_client import BaseClient
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_triggers import task_trigger_service
from app.web.notifications import router

pytest_plugins = ("tests.jobs.test_p22_t140_vk_renewal_db",)
pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


@pytest.fixture
async def search(lane):
    lane.plan["steps"][0]["window"] = {"type": "rolling", "days": 1}
    with lane.scope():
        ref = await execution_plan_service.publish(lane.task, lane.ref.task_version, json.dumps(lane.plan))
        receipt = await task_trigger_service.configure(
            lane.task, revision=ref.revision, expected_version=ref.task_version, enabled=True
        )
    lane.trigger = receipt.trigger_id
    lane.revision = ref.revision
    lane.due = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=25)
    lane.start = lane.due.replace(hour=0, minute=0, second=0)
    async with async_session_maker() as db, db.begin():
        await db.execute(update(TaskTrigger).where(TaskTrigger.id == lane.trigger).values(next_due_at=lane.due))
        row = await db.get(UserCredential, lane.pin)
        row.meta = {**row.meta, "user_id": 4312}
        row.updated_at = datetime.now(timezone.utc)
    return lane


async def _tick(search, at=None):
    with tenant_scope(search.tenant):
        return await task_trigger_service.tick(search.tenant, at or datetime.now(timezone.utc))


async def _jobs(search):
    async with async_session_maker() as db:
        return (await db.scalars(select(TaskRun).where(TaskRun.task_id == search.task).order_by(TaskRun.id))).all()


async def _execute(search, run):
    with tenant_scope(search.tenant):
        claim = await JobManager.claim_job(run.job_id)
        assert claim is not None
        return (await dispatcher._execute_claimed(claim))["status"]


async def _notifications(search, actor, role="owner"):
    app = FastAPI()
    app.include_router(router, prefix="/web")

    @app.middleware("http")
    async def web_scope(request, call_next):
        request.state.web_user = actor
        request.state.tenant_id = search.tenant
        with tenant_scope(search.tenant), permission_scope(actor, member_grants=workspace_grants(role)):
            return await call_next(request)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://schedule.test") as client:
        response = await client.get(
            "/web/notifications", headers={"X-App-Workspace": str(search.tenant), "X-App-User": str(actor.id)}
        )
        assert response.status_code == 200, response.text
        return response.json()["search_pauses"]


async def _oauth(search, monkeypatch, subject=4312):
    state = uuid4().hex
    calls = []

    async def exchange(payload):
        assert payload["grant_type"] == "authorization_code" and payload["state"] == state
        assert payload["code_verifier"] == "synthetic"
        calls.append(subject)
        return {"user_id": subject, "access_token": "test-rotated", "expires_in": 3600, "scope": "wall"}

    with search.scope(), monkeypatch.context() as patch:
        patch.setattr(vk_oauth, "_post_form", exchange)
        await vk_oauth._store_pending(user_id=search.owner, tenant_id=search.tenant, state=state, verifier="synthetic")
        await vk_oauth.complete_authorization("fixture", state)
    assert calls == [subject]


async def _expired(search):
    async with async_session_maker() as db, db.begin():
        row = await db.get(UserCredential, search.pin)
        row.expires_at = search.due - timedelta(hours=1)
        row.refresh_secret_encrypted = None
        row.meta = {**row.meta, "refresh_available": False}
    assert (await _tick(search))["failed"] == 1
    assert not await _jobs(search)
    async with async_session_maker() as db:
        trigger = await db.get(TaskTrigger, search.trigger)
        assert not trigger.enabled and trigger.search_from == search.start
        assert trigger.search_hold["reason"] == "reconnect"


async def test_expired_before_admission_exact_owner_reconnect_and_concurrent_tick(search, workspace, monkeypatch):
    await _expired(search)
    assert await _notifications(search, workspace.user) == [
        {"task_id": search.task, "provider": "vk", "reconnect": True}
    ]
    assert not await _notifications(search, workspace.other_user, "viewer")
    await _oauth(search, monkeypatch, subject=8451)
    assert (await _tick(search))["enqueued"] == 0
    assert (await _notifications(search, workspace.user))[0]["reconnect"] is False
    await _oauth(search, monkeypatch)
    now = datetime.now(timezone.utc)
    results = await asyncio.gather(_tick(search, now), _tick(search, now))
    assert sum(item["enqueued"] for item in results) == 1
    assert not await _notifications(search, workspace.user)
    (run,) = await _jobs(search)
    assert await _execute(search, run) == "done"
    assert search.reads == [("wall.get", "test-rotated")]
    async with async_session_maker() as db:
        trigger = await db.get(TaskTrigger, search.trigger)
        assert trigger.search_from == search.start + timedelta(days=7)
        assert (await db.get(TaskRun, run.id)).result["coverage"] == "partial"
        assert trigger.enabled and trigger.search_hold is None
    # A new scheduler process can consume the next proven interval. No
    # coverage or recurrence depends on the old worker's memory.
    assert (await _tick(search))["enqueued"] == 1
    _, continuation = await _jobs(search)
    assert await _execute(search, continuation) == "done"
    async with async_session_maker() as db:
        assert (await db.get(TaskTrigger, search.trigger)).search_from == search.start + timedelta(days=14)


@pytest.mark.parametrize("error", [5, 7, 15, "request"])
async def test_failed_worker_retained_and_only_exact_login_recovers(search, workspace, monkeypatch, error):
    calls = []

    async def deny(_client, method, params, **kwargs):
        assert method == "wall.get" and params["access_token"] == "test-access-1"
        calls.append(method)
        if error == "request":
            raise TimeoutError("private-not-for-notice")
        return {"error": {"error_code": error, "error_msg": "private-not-for-notice"}}

    assert (await _tick(search))["enqueued"] == 1
    (run,) = await _jobs(search)
    with monkeypatch.context() as patch:
        patch.setattr(BaseClient, "_make_request", deny)
        assert await _execute(search, run) == "failed"
    assert calls == ["wall.get"]
    async with async_session_maker() as db:
        assert (await db.get(TaskRun, run.id)).status == (await db.get(Job, run.job_id)).status == "failed"
        trigger = await db.get(TaskTrigger, search.trigger)
        assert not trigger.enabled and trigger.search_from == search.start
        assert "private" not in json.dumps(trigger.search_hold)
    assert await _notifications(search, workspace.user) == [
        {"task_id": search.task, "provider": "vk", "reconnect": error == 5}
    ]
    assert (await _tick(search))["enqueued"] == 0
    await _oauth(search, monkeypatch)
    assert (await _tick(search))["enqueued"] == int(error == 5)
    runs = await _jobs(search)
    assert runs[0].id == run.id and runs[0].status == "failed"
    if error == 5:
        assert len(runs) == 2 and runs[1].job_id != run.job_id
        assert await _execute(search, runs[1]) == "done"
        assert search.reads == [("wall.get", "test-rotated")]


@pytest.mark.parametrize("reason", ["pause", "disable", "deadline", "cancel", "revision"])
async def test_no_reactivation_after_user_decision_or_stale_schedule(search, monkeypatch, reason):
    await _expired(search)
    with search.scope():
        current = await task_service.get(search.task)
        if reason == "pause":
            await task_service.pause(search.task, current.version, "Intentional pause")
        elif reason == "disable":
            await task_trigger_service.configure(
                search.task, revision=search.revision, expected_version=current.version, enabled=False
            )
        elif reason == "revision":
            await _oauth(search, monkeypatch)
            search.plan["steps"][0]["max_items"] = 3
            await execution_plan_service.publish(search.task, current.version, json.dumps(search.plan))
        else:
            async with async_session_maker() as db, db.begin():
                task = await db.get(Task, search.task)
                if reason == "deadline":
                    task.due_at = search.due + timedelta(days=1)
                else:
                    task.status = "cancelled"
    await _oauth(search, monkeypatch)
    assert (await _tick(search))["enqueued"] == 0 and not await _jobs(search)
    assert not search.reads and not search.refresh


async def test_downgrade_refuses_to_lose_a_hold(search):
    from alembic import command
    from alembic.config import Config

    from app.core.database import engine
    from tests.support.schema_guard import require_isolated_schema

    schema = require_isolated_schema()
    config = Config("alembic.ini")
    await _expired(search)
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        version = connection.exec_driver_sql(
            f"SELECT version_num FROM {connection.dialect.identifier_preparer.quote_schema(schema)}.alembic_version"
        ).scalar_one()
        if version != "0003":
            pytest.skip("Downgrade drill needs the isolated 0003 migration graph")
        with pytest.raises(RuntimeError, match="scheduled_search_progress_inverse_refused"), connection.begin_nested():
            command.downgrade(config, "0002")
    async with async_session_maker() as db:
        trigger = await db.get(TaskTrigger, search.trigger)
        assert not trigger.enabled and trigger.search_from == search.start
        assert trigger.search_hold["reason"] == "reconnect"


async def test_volume_limit_holds_original_interval_across_renewal(search, workspace, monkeypatch):
    from app.core.config import settings

    calls = []
    posts = [
        {"id": d, "owner_id": -101, "date": int((search.start + timedelta(days=d)).timestamp()), "text": f"post {d}"}
        for d in (6, 4, 2, 1)
    ]

    async def dense(_client, method, params, **kwargs):
        assert method == "wall.get" and params["access_token"] == "test-access-1"
        assert params["start_time"] == search.start.timestamp()
        offset = params["offset"]
        assert params["count"] == 2 and offset in (0, 2)
        calls.append(offset)
        return {"response": {"count": len(posts), "items": posts[offset : offset + 2]}}

    monkeypatch.setattr(settings, "SOCIAL_PAGE_SIZE", 2)
    monkeypatch.setattr(BaseClient, "_make_request", dense)
    assert (await _tick(search))["enqueued"] == 1
    (run,) = await _jobs(search)
    assert await _execute(search, run) == "failed"
    assert calls == [0, 2]
    await _oauth(search, monkeypatch)
    assert (await _tick(search, datetime.now(timezone.utc) + timedelta(days=1)))["enqueued"] == 0
    assert len(await _jobs(search)) == 1
    async with async_session_maker() as db:
        trigger = await db.get(TaskTrigger, search.trigger)
        assert not trigger.enabled and trigger.search_from == search.start
        assert trigger.search_hold["reason"] == "limit"
        failed = await db.get(TaskRun, run.id)
        assert failed.result["coverage"] == "partial"
        assert failed.result["steps"]["collect"]["error"] == "social_collection_limit"


async def test_active_or_unknown_claim_blocks_overlapping_search(search):
    assert (await _tick(search))["enqueued"] == 1
    (run,) = await _jobs(search)
    later = datetime.now(timezone.utc) + timedelta(minutes=10)
    assert (await _tick(search, later))["enqueued"] == 0
    with tenant_scope(search.tenant):
        job = await JobManager.claim_job(run.job_id)
        assert job is not None
        async with async_session_maker() as db, db.begin():
            stored = await db.get(Job, job.id)
            stored.locked_at = datetime.now(timezone.utc) - timedelta(hours=2)
        assert await JobManager().reap_stale(timeout_minutes=30) == 1
    assert (await _tick(search, later))["enqueued"] == 0
    (unknown,) = await _jobs(search)
    assert unknown.status == "unknown" and unknown.id == run.id
    assert not search.reads


async def test_login_cannot_bypass_changed_grant(search, workspace, monkeypatch):
    from app.models import Source

    await _expired(search)
    await _oauth(search, monkeypatch)
    async with async_session_maker() as db, db.begin():
        source = await db.get(Source, search.source)
        source.owner_user_id = workspace.other_user.id
    assert (await _tick(search))["enqueued"] == 0
    assert not await _jobs(search)
    async with async_session_maker() as db:
        trigger = await db.get(TaskTrigger, search.trigger)
        assert not trigger.enabled and trigger.search_from == search.start


@pytest.mark.parametrize("all_day", [False, True])
async def test_late_tick_collects_last_eligible_occurrence_only_until_deadline(search, monkeypatch, all_day):
    cutoff = search.due + timedelta(days=1)
    async with async_session_maker() as db, db.begin():
        task = await db.get(Task, search.task)
        if all_day:
            task.timezone = "Asia/Tokyo"
            zone = ZoneInfo(task.timezone)
            task.due_date = cutoff.astimezone(zone).date()
            cutoff = datetime.combine(task.due_date + timedelta(days=1), time.min, zone).astimezone(timezone.utc)
        else:
            task.due_at = cutoff
    calls = []

    async def wall(_client, method, params, **kwargs):
        assert method == "wall.get" and params["access_token"] == "test-access-1"
        calls.append((params["start_time"], params["end_time"]))
        items = [
            {"id": 2, "owner_id": -101, "date": int(cutoff.timestamp()), "text": "outside"},
            {"id": 1, "owner_id": -101, "date": int(cutoff.timestamp()) - 1, "text": "last second"},
        ]
        return {"response": {"count": len(items), "items": items}}

    monkeypatch.setattr(BaseClient, "_make_request", wall)
    assert (await _tick(search))["enqueued"] == 1
    (run,) = await _jobs(search)
    assert run.occurrence_at == search.due and run.effective_at == cutoff
    assert await _execute(search, run) == "done"
    assert calls == [(int(search.start.timestamp()), int(cutoff.timestamp()))]
    assert (await _tick(search))["enqueued"] == 0
    async with async_session_maker() as db:
        trigger = await db.get(TaskTrigger, search.trigger)
        assert not trigger.enabled and trigger.search_from == cutoff
        items = await db.scalars(select(CollectedItem.external_id).where(CollectedItem.source_id == search.source))
        assert items.all() == ["-101_1"]
        assert (await db.get(Task, search.task)).status == "done"


async def test_missing_personal_subject_cannot_authorize_scheduled_search(search):
    async with async_session_maker() as db, db.begin():
        vault = await db.get(UserCredential, search.pin)
        vault.meta = {k: v for k, v in vault.meta.items() if k != "user_id"}
    assert (await _tick(search))["failed"] == 1
    assert not await _jobs(search)
    async with async_session_maker() as db:
        trigger = await db.get(TaskTrigger, search.trigger)
        assert not trigger.enabled and trigger.search_hold["reason"] == "support"


@pytest.mark.parametrize("change", ["subject", "login"])
async def test_credential_rotation_between_reconnect_and_receipt_rolls_back_hold_release(search, monkeypatch, change):
    from sqlalchemy import event, text

    from app.core.database import async_engine, engine

    await _expired(search)
    await _oauth(search, monkeypatch)
    changes = []

    def rotate(_connection, _cursor, statement, *_):
        # A separate database session changes the vault row after preflight
        # but before the scheduler's final metadata snapshot.
        if changes or "UPDATE " not in statement or "task_triggers SET" not in statement:
            return
        with engine.begin() as other:
            other.execute(text("SET LOCAL lock_timeout = '2s'"))
            vault = other.execute(select(UserCredential.meta).where(UserCredential.id == search.pin)).scalar_one()
            if change == "subject":
                vault["user_id"] = 8451
            else:
                vault["oauth_login"] = uuid4().hex
            other.execute(update(UserCredential).where(UserCredential.id == search.pin).values(meta=vault))
        changes.append(change)

    event.listen(async_engine.sync_engine, "before_cursor_execute", rotate)
    try:
        result = await _tick(search)
    finally:
        event.remove(async_engine.sync_engine, "before_cursor_execute", rotate)
    assert changes == [change] and result == {"due": 1, "enqueued": 0, "failed": 0}
    assert not await _jobs(search) and not search.reads
    async with async_session_maker() as db:
        trigger = await db.get(TaskTrigger, search.trigger)
        assert not trigger.enabled and trigger.search_from == search.start
        assert trigger.search_hold["reason"] == "reconnect"
