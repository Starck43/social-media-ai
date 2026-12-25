"""Replay admission, worker scope and concurrent retention on the T85 private cluster."""

import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.jobs import progress
from app.jobs.claim_outcomes import JobClaim, OutcomeAck
from app.jobs.handlers import _resolve_sources
from app.jobs.lifecycle import _history_policy, cleanup_terminal_job_history
from app.models import AgentTask, Job
from app.models.managers.job_manager import JobManager
from tests.jobs.test_p22_t96_lane_lifetime_db import _lane
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import committed_contraction, observed_schedule_imports, without_schedules

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _expired(db, tenant, source_id, *, owner=None, status="done"):
    ids = [source_id]
    snapshot = {
        "version": 1,
        "task_id": owner,
        "generated_source_ids": ids if owner else [],
        "task_payload": {
            "source_ids": ids,
            "cli_dates": {"start_date": "2026-01-01", "end_date": "2026-01-02"},
        },
    }
    past = datetime.now(timezone.utc) - timedelta(days=3)
    row = Job(
        tenant_id=tenant,
        agent_task_id=owner,
        job_type="collect",
        payload={"source_ids": ids, "_effective_snapshot": snapshot},
        run_at=past,
        status=status,
        attempts=1,
        finished_at=past,
        result={"new_items": 0},
    )
    db.add(row)
    await db.flush()
    return row


async def _resolve_and_finish(manager, child, expected):
    claim = JobClaim.capture(child)
    token = progress.bind(progress.ProgressSession(claim))
    try:
        rows = await _resolve_sources(None, child.payload)
        assert [row.id for row in rows] == [expected]
    finally:
        progress.unbind(token)
    receipt = await manager.mark_done(child.id, {"synthetic": True}, claim=claim)
    assert receipt.acknowledgement == OutcomeAck.DONE


@pytest.mark.parametrize("status", ["done", "failed"])
async def test_retention_preserves_original_private_owner_until_replay_finishes(drill, workspace, vk_sources, status):
    tenant = workspace.tenants[0].id
    manager = JobManager()
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            owner = AgentTask(tenant_id=tenant, name="Owned lane", job_type="collect", cron_expr="@once")
            db.add(owner)
            await db.flush()
            lane = await _lane(db, workspace, vk_sources[0], owner_task_id=owner.id)
            parent = await _expired(db, tenant, lane, owner=owner.id, status=status)
            ordinary = await _expired(db, tenant, vk_sources[0], status=status)
        replay = await manager.enqueue_replay(parent.id, initiated_by_user_id=workspace.user.id)
        assert replay.agent_task_id is None and replay.payload["retry_of_task_id"] == owner.id
        assert await cleanup_terminal_job_history(tenant_id=tenant, batch_size=1) == 1
        async with async_session_maker() as db:
            assert await db.get(Job, ordinary.id) is None
            assert (await db.get(Job, parent.id)).payload == parent.payload
        child = await manager.claim_job(replay.id)
        assert await cleanup_terminal_job_history(tenant_id=tenant) == 0
        await _resolve_and_finish(manager, child, lane)
        assert await cleanup_terminal_job_history(tenant_id=tenant) == 1
        async with async_session_maker() as db:
            assert await db.get(Job, parent.id) is None
            assert (await db.get(Job, replay.id)).result == {"synthetic": True}


async def test_detached_replay_crosses_sealed_storage_once(drill, workspace, vk_sources):
    tenant = workspace.tenants[0].id
    shared, foreign = vk_sources
    manager = JobManager()
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            parent = await _expired(db, tenant, shared)
            held = await _expired(db, tenant, shared, status="failed")
            held.result = {"review_required": True}
            other = await _expired(db, workspace.tenants[1].id, foreign)
        replay = await manager.enqueue_replay(parent.id, initiated_by_user_id=workspace.user.id)
        async with without_schedules(seal=True, sources=True):
            assert await manager.source_activity(shared) == {"collect": True, "analyze": False}
            assert await manager.source_activity(foreign) == {"collect": False, "analyze": False}
            assert await cleanup_terminal_job_history(tenant_id=tenant) == 0
            with pytest.raises(ValueError, match="уже поставлен"):
                await manager.enqueue_replay(parent.id, initiated_by_user_id=workspace.user.id)
            child = await manager.claim_job(replay.id)
            assert child.agent_task_id is None and child.initiated_by_user_id == workspace.user.id
            assert child.payload["_effective_snapshot"] == parent.payload["_effective_snapshot"]
            assert await cleanup_terminal_job_history(tenant_id=tenant) == 0
            await _resolve_and_finish(manager, child, shared)
            assert await cleanup_terminal_job_history(tenant_id=tenant) == 1
        assert await manager.claim_job(replay.id) is None
        async with async_session_maker() as db:
            assert await db.get(Job, parent.id) is None
            assert (await db.get(Job, replay.id)).payload["retry_of_job_id"] == parent.id
            assert (await db.get(Job, held.id)).result == {"review_required": True}
            assert (await db.get(Job, other.id)).tenant_id == workspace.tenants[1].id


async def test_retention_defaults_and_live_policy_after_committed_restore(drill, workspace, vk_sources):
    if not os.environ.get("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires the named disposable clone for committed removal")
    tenant = workspace.tenants[0].id
    now = datetime.now(timezone.utc)

    async def terminal_pair():
        async with async_session_maker() as db, db.begin():
            done = await _expired(db, tenant, vk_sources[0])
            failed = await _expired(db, tenant, vk_sources[0], status="failed")
            done.finished_at = now - timedelta(hours=30)
            failed.finished_at = now - timedelta(hours=18)
            return done.id, failed.id

    with workspace.scope():
        done, failed = await terminal_pair()
        async with committed_contraction():
            with observed_schedule_imports() as imports:
                assert await _history_policy(tenant) is None
                assert await cleanup_terminal_job_history(tenant_id=tenant, now=now) == 1
            assert imports == []
            assert await Job.objects.get(id=done) is None
            assert await Job.objects.get(id=failed) is not None

        # Only seed overrides after pg_restore. Never contract an active policy.
        for name, hours, active in (("older", 6, True), ("current", 48, True), ("invalid", 0, True), ("off", 1, False)):
            await create_legacy_schedule(
                name=name,
                job_type="prune",
                cron_expr="0 9 * * *",
                is_active=active,
                payload={"mode": "job_history", "success_hours": hours, "failure_hours": 12},
            )
        assert await _history_policy(tenant) == (48, 12)
        new_done, new_failed = await terminal_pair()
        assert await cleanup_terminal_job_history(tenant_id=tenant, now=now) == 2
        assert await Job.objects.get(id=new_done) is not None
        assert await Job.objects.get(id=failed) is None
        assert await Job.objects.get(id=new_failed) is None


async def test_missing_seal_blocks_cleanup_before_deletion(drill, workspace, vk_sources):
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            parent = await _expired(db, workspace.tenants[0].id, vk_sources[0])
        async with without_schedules():
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await cleanup_terminal_job_history(tenant_id=parent.tenant_id)
        assert await Job.objects.get(id=parent.id) is not None


async def test_retention_skips_locked_admission_and_ignores_foreign_retry(drill, workspace, vk_sources):
    tenant, other = workspace.tenants
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            parent = await _expired(db, tenant.id, vk_sources[0])
            ordinary = await _expired(db, tenant.id, vk_sources[0])
            db.add(
                Job(
                    tenant_id=other.id,
                    job_type="collect",
                    run_at=ordinary.run_at,
                    payload={"retry_of_job_id": ordinary.id},
                )
            )
        async with async_session_maker() as db, db.begin():
            # Hold the same parent lock as enqueue_replay before its insert is visible.
            await JobManager.lock_source_admission(db, tenant.id)
            assert await db.scalar(select(Job.id).filter_by(id=parent.id).with_for_update()) == parent.id
            deleted = await asyncio.wait_for(cleanup_terminal_job_history(tenant_id=tenant.id), timeout=5)
            assert deleted == 1
            assert await db.get(Job, ordinary.id) is None
            assert await db.get(Job, parent.id) is not None
        assert await cleanup_terminal_job_history(tenant_id=tenant.id) == 1


@pytest.mark.parametrize("queued", [False, True])
async def test_private_release_fences_replay_before_and_after_admission(drill, workspace, vk_sources, queued):
    from sqlalchemy import update

    from app.models import Source
    from app.models.collection.collection_seen import CollectionSeen

    tenant = workspace.tenants[0].id
    shared = vk_sources[0]
    manager = JobManager()
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            owner = AgentTask(tenant_id=tenant, name="Original lane", job_type="collect", cron_expr="@once")
            db.add(owner)
            await db.flush()
            lane = await _lane(db, workspace, shared, owner_task_id=owner.id)
            parent = await _expired(db, tenant, lane, owner=owner.id)
        if queued:
            replay = await manager.enqueue_replay(parent.id, initiated_by_user_id=workspace.user.id)

        async with async_session_maker() as db, db.begin():
            await db.execute(update(Source).filter_by(id=lane).values(owner_task_id=None, is_active=False))

        refusal = "Источник прошлого запуска больше недоступен"
        if queued:
            child = await manager.claim_job(replay.id)
            token = progress.bind(progress.ProgressSession(JobClaim.capture(child)))
            try:
                with pytest.raises(ValueError, match=refusal):
                    await _resolve_sources(None, child.payload)
            finally:
                progress.unbind(token)
        else:
            with pytest.raises(ValueError, match=refusal):
                await manager.enqueue_replay(parent.id, initiated_by_user_id=workspace.user.id)

        assert [row.id for row in await _resolve_sources(None)] == [shared]
        assert not await _resolve_sources(None, {"source_ids": [shared, lane]})
        async with async_session_maker() as db:
            source = await db.get(Source, lane)
            assert source.lane_private and not source.is_active and source.owner_task_id is None
            assert await db.scalar(select(CollectionSeen.id).filter_by(tenant_id=tenant, source_id=lane))
            assert (await db.get(Job, parent.id)).payload == parent.payload
            ids = set(await db.scalars(select(Job.id).filter_by(tenant_id=tenant)))
            assert ids == ({parent.id, replay.id} if queued else {parent.id})


@pytest.mark.parametrize("case", ["foreign", "bypass", "overflow"])
async def test_retention_refuses_wrong_workspace_before_sql(drill, workspace, case):
    from app.core.tenant_context import tenant_scope
    from tests.shared.maintenance_storage import observed_sql

    tenant, foreign = (row.id for row in workspace.tenants)
    scope = tenant_scope(tenant, bypass=True) if case == "bypass" else workspace.scope()
    with scope, observed_schedule_imports() as imports, observed_sql() as statements:
        if case == "overflow":
            with pytest.raises(ValueError):
                await cleanup_terminal_job_history(tenant_id=2**31)
        else:
            with pytest.raises(PermissionError):
                await _history_policy(foreign if case == "foreign" else tenant)
        assert not statements and not imports


async def test_retention_only_reads_job_history_overrides(drill, workspace):
    from tests.shared.maintenance_storage import observed_sql

    with workspace.scope():
        for mode in ("job_history", "data"):
            await create_legacy_schedule(
                name=mode,
                job_type="prune",
                cron_expr="0 9 * * *",
                payload={"mode": mode, "success_hours": 3},
            )
        with observed_sql() as statements:
            assert await _history_policy(workspace.tenants[0].id) == (3, 24)
        reads = [q for q in statements if "FROM t12_drill.agent_tasks" in q]
        assert len(reads) == 1 and "payload ->>" in reads[0]
