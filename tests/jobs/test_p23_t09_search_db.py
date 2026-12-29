"""Linked one-shot search cursor ownership and continuation through real queue claims."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.core.config import settings
from app.core.database import async_session_maker
from app.models.planner import TaskTrigger
from app.models.planner.task_run import TaskSearchBatch
from app.models.tenancy.service_plan import SearchDailyUsage
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.dependencies import DependencyChange, DependencyEdit, dependency_service
from app.services.social.vk_client import BaseClient
from app.services.task_run_prerequisites import activation_service
from app.services.task_search_batches import action
from tests.jobs.test_p22_t165_schedule_db import _execute, _expired, _jobs, _oauth, _tick
from tests.jobs.test_p22_t166_batches_db import provider

pytest_plugins = ("tests.jobs.test_p22_t165_schedule_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
async def _cleanup_search_usage(search):
    # The sponsor ledger outlives its synthetic tenant and user.
    owned = SearchDailyUsage.holder_id == search.owner
    try:
        yield
    finally:
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(SearchDailyUsage).where(owned))
            assert await db.scalar(select(SearchDailyUsage.holder_id).where(owned)) is None


async def _edit(search, before, operation):
    task = await task_service.get(search.task)
    await dependency_service.apply(
        DependencyEdit(
            expected_versions={before.id: before.version, task.id: task.version},
            changes=[
                DependencyChange(
                    operation=operation,
                    predecessor_id=before.id,
                    successor_id=task.id,
                    requires="success" if operation == "add" else None,
                )
            ],
        )
    )


async def _activate(search, *, backlog=False):
    with search.scope():
        before = await task_service.create(CreateTask(title="Manual approval"))
        await _edit(search, before, "add")
        await task_service.complete(before.id, before.version)
        preview = await activation_service.preview(search.task, "activate")
        await activation_service.confirm(search.task, "activate", preview["confirmation"])
        before = await task_service.get(before.id)
    if not backlog:
        search.due = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=1)
        search.start = search.due.replace(hour=0, minute=0, second=0)
    async with async_session_maker() as db, db.begin():
        (await db.get(TaskTrigger, search.trigger)).next_due_at = search.due
    return before


async def test_removing_last_link_never_converts_search_to_recurring(search):
    before = await _activate(search)
    assert (await _tick(search))["enqueued"] == 1
    (run,) = await _jobs(search)
    assert await _execute(search, run) == "done"
    with search.scope():
        await _edit(search, before, "remove")
    assert (await _tick(search, datetime.now(timezone.utc) + timedelta(hours=1)))["enqueued"] == 0
    assert len(await _jobs(search)) == 1
    async with async_session_maker() as db:
        assert not (await db.get(TaskTrigger, search.trigger)).enabled


@pytest.mark.parametrize("stage", ["admission", "worker"])
async def test_one_shot_search_keeps_verified_reconnect(search, monkeypatch, stage):
    await _activate(search)
    if stage == "admission":
        await _expired(search)
    else:
        calls = []

        async def deny(_client, method, params, **kwargs):
            assert method == "wall.get" and params["access_token"] == "test-access-1"
            calls.append(method)
            return {"error": {"error_code": 5, "error_msg": "synthetic denial"}}

        first_at = datetime.now(timezone.utc) - timedelta(hours=1)
        async with async_session_maker() as db, db.begin():
            (await db.get(TaskTrigger, search.trigger)).next_due_at = first_at
        assert (await _tick(search, first_at))["enqueued"] == 1
        (run,) = await _jobs(search)
        with monkeypatch.context() as patch:
            patch.setattr(BaseClient, "_make_request", deny)
            assert await _execute(search, run) == "failed"
        assert calls == ["wall.get"]
    assert (await _tick(search))["enqueued"] == 0
    async with async_session_maker() as db:
        assert (await db.get(TaskTrigger, search.trigger)).search_hold["reason"] == "reconnect"
    await _oauth(search, monkeypatch)
    ticks = await asyncio.gather(_tick(search), _tick(search))
    assert sum(result["enqueued"] for result in ticks) == 1
    runs = await _jobs(search)
    assert len(runs) == (2 if stage == "worker" else 1)
    if stage == "worker":
        async with async_session_maker() as db:
            failed = await db.get(TaskSearchBatch, runs[0].id)
            child = await db.get(TaskSearchBatch, runs[-1].id)
            assert child.parent_id == failed.run_id
            assert child.snapshot["target"] == failed.snapshot["target"] == first_at.isoformat()
            assert child.snapshot["start"] == failed.snapshot["start"]
    assert await _execute(search, runs[-1]) == "done"
    assert search.reads == [("wall.get", "test-rotated")]
    assert (await _tick(search, datetime.now(timezone.utc) + timedelta(hours=1)))["enqueued"] == 0


@pytest.mark.parametrize("mode", ["approved", "slice"])
async def test_one_shot_search_continues_only_the_original_batch(search, monkeypatch, mode):
    await _activate(search, backlog=mode == "slice")
    if mode == "approved":
        monkeypatch.setattr(settings, "SOCIAL_BATCH_SCANNED", 2)
        calls = provider(monkeypatch, search.start, 3)
    assert (await _tick(search))["enqueued"] == 1
    (first,) = await _jobs(search)
    assert await _execute(search, first) == "done"
    if mode == "approved":
        assert calls == [(0, 2)] and (await _tick(search))["enqueued"] == 0
        with search.scope():
            await action(search.task, search.revision, first.id, "continue")
    ticks = await asyncio.gather(_tick(search), _tick(search))
    assert sum(result["enqueued"] for result in ticks) == 1
    _, second = await _jobs(search)
    async with async_session_maker() as db:
        row = await db.get(TaskSearchBatch, second.id)
        assert row.parent_id == first.id
        assert row.snapshot["target"] == (await db.get(TaskSearchBatch, first.id)).snapshot["target"]
    assert await _execute(search, second) == "done"
    if mode == "approved":
        assert calls == [(0, 2), (2, 2)]
        assert (await _tick(search, datetime.now(timezone.utc) + timedelta(hours=1)))["enqueued"] == 0
