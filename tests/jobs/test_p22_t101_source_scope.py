"""Check scoped queue eligibility and exercise private custody and recovery on the T101 drill cluster."""

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.core.database import async_session_maker
from app.jobs.handlers import _resolve_sources
from app.models import AgentScenario, CollectedItem, Job, Source, Tenant
from app.models.scheduling.agent_task import agent_task_sources
from app.services.collection.entitlement_policy import required_capabilities
from app.services.collection.schedule_sources import add_schedule_sources, get_schedule_sources
from app.services.collection.source_deletion import current_source_reader_keys
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_plans import apply_task_plan
from app.tasks.schedule_commands import ScheduleCommands
from tests.jobs.test_p22_t12_system_schedules import NOW
from tests.jobs.test_p22_t96_lane_lifetime_db import _lane
from tests.shared.legacy_admission import LegacyAdmission
from tests.shared.legacy_enqueue import admit_legacy_source_job, get_due
from tests.shared.legacy_schedules import AgentTask, schedule_rows
from tests.shared.legacy_source_links import LegacySourceLinks
from tests.shared.legacy_task_creation import seed_legacy_mirror
from tests.shared.maintenance_storage import observed_sql, without_schedules

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _schedule(db, tenant, name, kind="collect", *, scenario_id=None):
    row = AgentTask(
        tenant_id=tenant,
        name=name,
        job_type=kind,
        cron_expr="@once",
        is_active=True,
        next_run_at=NOW,
        agent_scenario_id=scenario_id,
    )
    db.add(row)
    await db.flush()
    return row.id


async def _source_fields(db, shared, external_id):
    from app.types import SourceType

    return dict(
        platform_id=(await db.get(Source, shared)).platform_id,
        source_type=SourceType.SEARCH,
        name="Synthetic source",
        external_id=external_id,
    )


@pytest.mark.parametrize(
    "operation",
    ["create", "bulk", "base_bulk", "bind", "detach", "filtered", "card", "private", "tenant", "registered_tenant"],
)
async def test_direct_source_ownership_is_reserved(drill, workspace, vk_sources, operation):
    from app.models.managers.base_manager import BaseManager

    tenant, foreign = workspace.tenants
    card = None
    with workspace.scope():
        if operation == "card":
            card = await task_service.create(CreateTask(title="Unrelated task"))
        async with async_session_maker() as db:
            manager = BaseManager(Source)
            owner = await _schedule(db, tenant.id, "Historical owner")
            shared = vk_sources[0]
            lane = await _lane(db, workspace, shared, owner_task_id=owner)
            fields = await _source_fields(db, shared, "ordinary")
            linked = dict(fields, external_id="linked", owner_task_id=owner)
            transaction = db.get_transaction()
            with pytest.raises(PermissionError, match="Source[.]|source_lane_ownership_reserved"):
                if operation == "create":
                    await manager.create(session=db, **linked)
                elif operation in {"bulk", "base_bulk"}:
                    target = Source.objects if operation == "bulk" else manager
                    await target.bulk_create([fields, linked], session=db)
                elif operation == "bind":
                    await manager.update_by_id(shared, session=db, owner_task_id=owner)
                elif operation == "detach":
                    await manager.update_by_id(lane, session=db, owner_task_id=None)
                elif operation == "filtered":
                    await Source.objects.filter(session=db, id=lane).update(owner_task_id=None)
                elif operation == "card":
                    await manager.filter(session=db, id=shared).update(owner_card_id=card.id)
                elif operation == "private":
                    await manager.create(session=db, lane_private=True, **fields)
                else:
                    target = Source.objects if operation == "registered_tenant" else manager
                    await target.create(session=db, tenant=await db.get(Tenant, foreign.id), **fields)
            assert transaction is not None and db.get_transaction() is transaction
            assert await manager.count(session=db) == 2
            assert (await db.get(Source, lane)).owner_task_id == owner
            assert not (await db.get(Source, shared)).lane_private
            assert not await db.scalar(select(Source.id).where(Source.external_id.in_(["ordinary", "linked"])))
            await db.rollback()


@pytest.mark.parametrize("operation", ["registered", "base", "filtered", "mixed", "quarantined", "canonical"])
async def test_direct_source_delete_excludes_private_lanes(drill, workspace, vk_sources, operation):
    from app.models.managers.base_manager import BaseManager

    shared, foreign = vk_sources
    with workspace.scope():
        card = await task_service.create(CreateTask(title="Dormant owner")) if operation == "canonical" else None
        async with async_session_maker() as db:
            manager = BaseManager(Source)
            if card:
                lane = await _lane(db, workspace, shared, owner_card_id=card.id)
            else:
                owner = await _schedule(db, workspace.tenants[0].id, "Historical owner")
                lane = await _lane(db, workspace, shared, owner_task_id=owner)
            if operation == "quarantined":
                await Source.objects.update_by_id(lane, session=db, owner_task_id=None)
            transaction = db.get_transaction()
            if operation == "registered":
                assert not await Source.objects.delete_by_id(lane, session=db)
            elif operation == "base":
                assert not await manager.delete_by_id(lane, session=db)
            elif operation == "mixed":
                assert await manager.delete(session=db, id__in=[shared, lane, foreign]) == 1
                assert await db.get(Source, shared) is None
            else:
                assert await Source.objects.filter(session=db, id=lane).delete() == 0
            assert transaction is not None and db.get_transaction() is transaction
            assert (await db.get(Source, lane)).lane_private
            assert await db.get(Source, foreign) is not None
            await db.rollback()
        assert await Source.objects.get(id=shared) is not None


async def test_source_owner_admission_and_handback(drill, workspace, vk_sources):
    from app.models.managers.base_manager import BaseManager
    from tests.shared.maintenance_storage import contract_schedules

    tenant, foreign = workspace.tenants
    shared = vk_sources[0]
    with workspace.scope():
        async with async_session_maker() as db:
            fields = await _source_fields(db, shared, "validated")
            point = await db.begin_nested()
            await contract_schedules(db)
            with pytest.raises(PermissionError, match="retired_schedule_reference"):
                await Source.objects.create(session=db, owner_task_id=71, **fields)
            with pytest.raises(PermissionError, match="retired_schedule_reference"):
                await Source.objects.update_by_id(shared, session=db, owner_task_id=71)
            ordinary = await Source.objects.create(session=db, **fields)
            assert await Source.objects.delete_by_id(ordinary.id, session=db)
            assert db.get_nested_transaction() is point
            await point.rollback()

            owner = await _schedule(db, tenant.id, "Restored owner")
            other = await _schedule(db, tenant.id, "Unrelated owner")
            hidden = await _schedule(db, foreign.id, "Foreign owner")
            for invalid in (True, -1, 2**31, hidden):
                with pytest.raises(ValueError):
                    await Source.objects.create(session=db, owner_task_id=invalid, **fields)
                with pytest.raises(ValueError):
                    await Source.objects.update_by_id(shared, session=db, owner_task_id=invalid)
            lane = await Source.objects.create(session=db, owner_task_id=owner, **fields)
            assert lane.lane_private and lane.owner_task_id == owner
            with pytest.raises(ValueError, match="cannot be reassigned"):
                await Source.objects.update_by_id(lane.id, session=db, owner_task_id=other)
            for reserved in ({"owner_card_id": None}, {"lane_private": False}):
                with pytest.raises(PermissionError, match="source_lane_ownership_reserved"):
                    await Source.objects.update_by_id(lane.id, session=db, **reserved)
            detached = await Source.objects.update_by_id(lane.id, session=db, owner_task_id=None)
            assert detached.owner_task_id is None and detached.lane_private and not detached.is_active
            assigned = await Source.objects.update_by_id(shared, session=db, owner_task_id=owner)
            assert assigned.lane_private and assigned.owner_task_id == owner
            ordinary = await BaseManager(Source).create(session=db, **dict(fields, external_id="unlinked"))
            assert await Source.objects.update_by_id(ordinary.id, session=db, name="Edited")
            assert await Source.objects.delete_by_id(ordinary.id, session=db)
            await db.rollback()
        assert not (await Source.objects.get(id=shared)).lane_private
        assert not await Source.objects.exists(external_id="validated")


async def test_filtered_delete_keeps_an_explicit_transaction(drill, workspace):
    from app.models.managers.base_manager import BaseManager

    with workspace.scope():
        async with async_session_maker() as db:
            point = await db.begin_nested()
            assert await BaseManager(CollectedItem).filter(session=db, id=-1).delete() == 0
            assert db.get_nested_transaction() is point
            await point.rollback()


@pytest.mark.parametrize("filtered", [False, True])
async def test_direct_delete_rechecks_concurrent_lane_assignment(drill, workspace, vk_sources, filtered):
    import asyncio

    from sqlalchemy import text

    shared = vk_sources[0]
    with workspace.scope():
        async with async_session_maker() as assigning, async_session_maker() as deleting:
            owner = await _schedule(assigning, workspace.tenants[0].id, "New owner")
            lane = await Source.objects.update_by_id(shared, session=assigning, owner_task_id=owner)
            assert lane.lane_private and lane.owner_task_id == owner
            pid = await deleting.scalar(text("SELECT pg_backend_pid()"))
            transaction = deleting.get_transaction()

            async with asyncio.TaskGroup() as group:
                if filtered:
                    operation = Source.objects.filter(session=deleting, id=shared).delete()
                else:
                    operation = Source.objects.delete_by_id(shared, session=deleting)
                removal = group.create_task(operation)
                blocked = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
                async with asyncio.timeout(5):
                    while not await assigning.scalar(blocked, {"pid": pid}):
                        await asyncio.sleep(0.01)
                await assigning.commit()
            assert not removal.result()
            assert transaction is not None and deleting.get_transaction() is transaction
            assert (await deleting.get(Source, shared)).owner_task_id == owner
            await deleting.rollback()
        assert (await Source.objects.get(id=shared)).owner_task_id == owner


@pytest.mark.parametrize("operation", ["construct", "replace", "append", "remove", "clear"])
async def test_schedule_source_projection_cannot_write_links(drill, workspace, vk_sources, operation):
    from sqlalchemy.orm import selectinload

    shared = vk_sources[0]
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db:
            source = await db.get(Source, shared)
            other = Source(
                tenant_id=tenant,
                platform_id=source.platform_id,
                name="Another shared source",
                source_type=source.source_type,
                external_id="another",
            )
            db.add(other)
            await db.flush()
            if operation == "construct":
                task = AgentTask(tenant_id=tenant, name="New", job_type="collect", cron_expr="@once", sources=[source])
                db.add(task)
                await db.flush()
                expected = []
            else:
                task_id = await _schedule(db, tenant, "Explicit")
                await db.execute(agent_task_sources.insert().values(agent_task_id=task_id, source_id=shared))
                task = await db.get(AgentTask, task_id, options=[selectinload(AgentTask.sources)])
                assert task.sources == [source]
                if operation == "replace":
                    task.sources = [other]
                elif operation == "append":
                    task.sources.append(other)
                elif operation == "remove":
                    task.sources.remove(source)
                else:
                    task.sources.clear()
                expected = [shared]

            await db.flush()
            assert await get_schedule_sources(task.id, session=db) == expected
            # A fresh projection, not the caller's local list, controls the next admission.
            await db.refresh(task, attribute_names=["sources"])
            assert [row.id for row in task.sources] == expected
            if expected:
                assert [row.id for row in await _resolve_sources(task)] == [shared]
            else:
                assert not task.sources
            await db.rollback()


@pytest.mark.parametrize("loaded", [True, False])
async def test_schedule_removal_leaves_link_cleanup_to_the_fk(drill, workspace, vk_sources, loaded):
    from sqlalchemy import event

    tenant = workspace.tenants[0].id
    shared = vk_sources[0]
    with workspace.scope():
        async with async_session_maker() as db:
            task_id = await _schedule(db, tenant, "Removal")
            await db.execute(agent_task_sources.insert().values(agent_task_id=task_id, source_id=shared))
            point = await db.begin_nested()
            task = await db.get(AgentTask, task_id)
            if loaded:
                await db.refresh(task, attribute_names=["sources"])
                assert [source.id for source in task.sources] == [shared]
            connection = (await db.connection()).sync_connection
            statements = []

            def capture(conn, cursor, statement, parameters, context, executemany):
                if "agent_task_sources" in statement:
                    statements.append(statement)

            event.listen(connection, "before_cursor_execute", capture)
            try:
                await db.delete(task)
                await db.flush()
            finally:
                event.remove(connection, "before_cursor_execute", capture)
            assert not statements
            assert not await db.scalar(
                select(agent_task_sources.c.source_id).where(agent_task_sources.c.agent_task_id == task_id)
            )
            assert await db.get(Source, shared) is not None
            await point.rollback()
            assert await get_schedule_sources(task_id, session=db) == [shared]
            await db.rollback()


async def _loaded(task_id):
    return (await schedule_rows.filter(id=task_id).prefetch_related("sources"))[0]


@pytest.mark.parametrize(
    "active_source,active_scenario,expected",
    [
        pytest.param(True, False, False, id="inactive-scenario"),
        pytest.param(False, None, False, id="inactive-source"),
        pytest.param(True, None, True, id="no-scenario"),
        pytest.param(True, True, True, id="active-source"),
    ],
)
async def test_due_explicit_source_requires_active_inputs(
    workspace, vk_sources, active_source, active_scenario, expected
):
    tenant, shared = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            # The unrelated active source must never substitute for the explicit link.
            source = await db.get(Source, shared)
            linked = Source(
                tenant_id=tenant,
                name="Selected",
                platform_id=source.platform_id,
                external_id="102",
                source_type=source.source_type,
                is_active=active_source,
            )
            db.add(linked)
            scenario = None
            if active_scenario is not None:
                scenario = AgentScenario(
                    tenant_id=tenant, name="Synthetic", base_prompt="Synthetic only", is_active=active_scenario
                )
                db.add(scenario)
            await db.flush()
            task = await _schedule(db, tenant, "Explicit", scenario_id=scenario.id if scenario else None)
            assert await add_schedule_sources(task, [linked.id], session=db) == 1
        due = await get_due(NOW)
        assert [row.id for row in due] == ([task] if expected else [])


@pytest.mark.parametrize("kind,expected", [("collect", False), ("reflect", True)])
async def test_due_without_any_source_respects_job_type_and_workspace(workspace, kind, expected):
    tenant, other = (row.id for row in workspace.tenants)
    async with async_session_maker() as db, db.begin():
        task = await _schedule(db, tenant, "No sources", kind)
        neighbor = await _schedule(db, other, "Foreign", "reflect")
    with workspace.scope():
        assert [row.id for row in await get_due(NOW)] == ([task] if expected else [])
    with workspace.scope(1):
        assert [row.id for row in await get_due(NOW)] == [neighbor]


@pytest.mark.parametrize("kind", ["collect", "analyze"])
async def test_unlinked_snapshot_matches_worker_and_never_resets_attempts(drill, workspace, vk_sources, kind):
    shared, foreign = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            owner = await _schedule(db, tenant, "Private owner")
            other = await _schedule(db, tenant, "Unlinked", kind)
            lane = await _lane(db, workspace, shared, owner_task_id=owner)
            await db.execute(agent_task_sources.insert().values(agent_task_id=owner, source_id=lane))
            if kind == "analyze":
                for source in (shared, lane):
                    db.add(CollectedItem(tenant_id=tenant, source_id=source, content_hash="a" * 64, analyze_attempts=3))

        assert await LegacyAdmission().get_workspace_active_source_ids() == {shared}
        assert [r.id for r in await _resolve_sources(await _loaded(owner))] == [lane]
        assert [r.id for r in await _resolve_sources(await _loaded(other))] == [shared]
        if kind == "analyze":
            with pytest.raises(TypeError, match="retry_exhausted"):
                await LegacyAdmission()._admit_task_run(other, now=NOW, retry_exhausted=True)
        receipt = await LegacyAdmission()._admit_task_run(other, now=NOW)
        assert receipt["status"] == "enqueued"
        async with async_session_maker() as db:
            job = await db.get(Job, receipt["job"].id)
            if kind == "analyze":
                attempts = await db.execute(select(CollectedItem.source_id, CollectedItem.analyze_attempts))
                assert dict(attempts.all()) == {shared: 3, lane: 3}
                assert "retry_reset_count" not in receipt
            snapshot = job.payload["_effective_snapshot"]
            assert snapshot["generated_source_ids"] == []
            assert snapshot["task_payload"]["source_ids"] == job.payload["source_ids"] == [shared]
            assert foreign not in job.payload["source_ids"]


async def test_explicit_analysis_retry_keeps_private_items_and_rolls_back_a_busy_reset(drill, workspace, vk_sources):
    from datetime import timedelta

    from app.jobs.claim_outcomes import JobClaim, OutcomeAck
    from app.jobs.source_activity import SourceJobBusy
    from app.models.managers.job_manager import JobManager

    tenant = workspace.tenants[0].id
    shared = vk_sources[0]
    jobs = JobManager()
    with workspace.scope():
        owner = await task_service.create(CreateTask(title="Private retry owner"))
        async with async_session_maker() as db, db.begin():
            lane = await _lane(db, workspace, shared, owner_card_id=owner.id)
            for n, (source, published) in enumerate(((shared, NOW), (lane, NOW), (shared, NOW - timedelta(days=1)))):
                db.add(
                    CollectedItem(
                        tenant_id=tenant,
                        source_id=source,
                        content_hash=str(n) * 64,
                        published_at=published,
                        analyze_attempts=3,
                    )
                )

        async def retry():
            async with async_session_maker() as db, db.begin():
                await jobs.lock_source_admission(db, tenant)
                assert await CollectedItem.objects.reset_attempts(db, shared, start_date=NOW, end_date=NOW) == 1
                return await jobs.admit_source_job("analyze", {"source_ids": [shared]}, session=db)

        async def attempts():
            async with async_session_maker() as db:
                return list(
                    await db.scalars(select(CollectedItem.analyze_attempts).order_by(CollectedItem.content_hash))
                )

        blocker = await jobs.admit_source_job("collect", {"source_ids": [shared]}, run_at=NOW)
        with pytest.raises(SourceJobBusy):
            await retry()
        assert await attempts() == [3, 3, 3]
        claim = JobClaim.capture(await jobs.claim_job(blocker.id, now=NOW))
        assert (await jobs.mark_done(blocker.id, claim=claim)).acknowledgement == OutcomeAck.DONE
        async with without_schedules(seal=True, sources=True):
            job = await retry()
            assert job.agent_task_id is None and job.payload["source_ids"] == [shared]
            assert await attempts() == [0, 3, 3]
        assert await attempts() == [0, 3, 3]


async def test_private_only_workspace_keeps_unlinked_occurrence_pending(drill, workspace, vk_sources):
    shared, _ = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            owner = await _schedule(db, tenant, "Lane owner")
            other = await _schedule(db, tenant, "No shared sources")
            await _lane(db, workspace, shared, owner_task_id=owner)
            await db.execute(update(Source).filter_by(id=shared).values(is_active=False))
        assert await LegacyAdmission().get_workspace_active_source_ids() == set()
        async with async_session_maker() as db:
            assert await required_capabilities(db, {}) == set()
        assert await LegacyAdmission()._admit_task_run(other, now=NOW, expected_next_run_at=NOW, scheduled=True) is None
        async with async_session_maker() as db:
            assert not await db.scalar(select(Job.id))
            row = await db.get(AgentTask, other)
            assert row.is_active and row.next_run_at == NOW and row.last_run_at is None


async def test_foreign_link_is_not_an_empty_selection(drill, workspace, vk_sources):
    shared, foreign = vk_sources
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task_id = await _schedule(db, workspace.tenants[0].id, "Historical invalid link")
            with pytest.raises(IntegrityError, match="Invalid workspace task source binding"):
                async with db.begin_nested():
                    await db.execute(agent_task_sources.insert().values(agent_task_id=task_id, source_id=foreign))
            foreign_row = await db.get(Source, foreign)
        # A stale prefetch from before the DB guard is a worker input only.
        task = await _loaded(task_id)
        assert not task.sources
        task.sources = [foreign_row]
        assert [s.id for s in task.sources] == [foreign]
        assert [r.id for r in await _resolve_sources(None)] == [shared]
        assert await _resolve_sources(task) == []


async def test_canonical_custody_is_a_dependency_without_generic_access(drill, workspace, vk_sources):
    shared, foreign = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Dormant owner"))
        async with async_session_maker() as db, db.begin():
            lane = await _lane(db, workspace, shared, owner_card_id=task.id)

        async def compare():
            async with async_session_maker() as db:
                row = await db.get(Source, lane)
                assert row.lane_private and not row.is_active
                assert row.owner_task_id is None and row.owner_card_id == task.id
                assert list(await db.scalars(select(Source.id).where(Source.available_for_task_binding(tenant)))) == [
                    shared
                ]
                readers = await current_source_reader_keys(db, tenant, [lane, shared, foreign])
                assert (await db.execute(select(readers))).all() == [(lane, task.id)]
            assert await LegacyAdmission().get_workspace_active_source_ids() == {shared}
            assert [r.id for r in await _resolve_sources(None)] == [shared]
            assert not await _resolve_sources(None, {"source_ids": [shared, lane]})

        await compare()
        async with without_schedules(seal=True, sources=True):
            await compare()
        await compare()


async def test_all_plan_preserves_only_its_own_private_source(drill, workspace, vk_sources):
    shared, _ = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            owner = await _schedule(db, tenant, "All with owned lane")
            other = await _schedule(db, tenant, "Excluded owner")
            lane = await _lane(db, workspace, shared, owner_task_id=owner)
            await _lane(db, workspace, shared, external_id="other", owner_task_id=other)
            await db.execute(agent_task_sources.insert().values(agent_task_id=owner, source_id=lane))
            row = await db.get(AgentTask, owner)
            plan = {
                "platforms": ["vk"],
                "source_scope": "all",
                "trigger": {"type": "once"},
                "vk_access": {"mode": "api"},
            }
            row.payload = apply_task_plan({}, plan, job_type="collect")
            saved = row.payload
        manager = LegacyAdmission()
        for override in (
            {"task_plan": {**plan, "vk_access": {"mode": "user", "credential_id": 87}}},
            {"source_ids": [shared]},
            {"cli_dates": {"start_date": "2026-01-01"}},
            {"force_refresh": True},
        ):
            with pytest.raises(TypeError, match="extra_payload"):
                await manager._admit_task_run(owner, now=NOW, extra_payload=override)
        receipt = await manager._admit_task_run(owner, now=NOW)
        assert receipt["status"] == "enqueued"
        payload = receipt["job"].payload
        assert payload["task_plan"]["vk_access"] == {"mode": "api"}
        assert payload["cli_dates"]["start_date"] == payload["cli_dates"]["end_date"]
        assert (await _loaded(owner)).payload == saved
        assert set(payload["source_ids"]) == {shared, lane}
        assert payload["_effective_snapshot"]["generated_source_ids"] == [lane]
        assert {r.id for r in await _resolve_sources(await _loaded(owner), payload)} == {shared, lane}


@pytest.mark.parametrize("kind", ["collect", "analyze"])
async def test_source_queue_keeps_transaction_and_tenant_boundaries(drill, workspace, vk_sources, kind):
    from app.core.tenant_context import TenantContextError
    from app.models.managers.job_manager import JobManager

    tenant, other = workspace.tenants
    manager = JobManager()
    with workspace.scope():
        payload = {"source_ids": [vk_sources[0]]}
        if kind == "collect":
            payload["_telegram_source_grants"] = {"forged": True}
        with pytest.raises(TenantContextError):
            await manager.enqueue(kind, payload, tenant_id=other.id)
        committed = await manager.enqueue(kind, payload)
        async with async_session_maker() as db:
            job = await db.get(Job, committed.id)
            assert job.tenant_id == tenant.id and job.payload["source_ids"] == [vk_sources[0]]
            if kind == "collect":
                assert job.payload["_telegram_source_grants"] == {}
            staged = await manager.enqueue(kind, payload, session=db)
            assert await db.get(Job, staged.id) is staged
            await db.rollback()
        async with async_session_maker() as db:
            assert list(await db.scalars(select(Job.id))) == [committed.id]


@pytest.mark.parametrize("kind", ["collect", "analyze"])
async def test_source_replacement_cannot_bypass_an_owned_job(drill, workspace, vk_sources, kind):
    from app.jobs.claim_outcomes import JobClaim, OutcomeAck
    from app.jobs.source_activity import SourceJobBusy
    from app.models.managers.job_manager import JobManager

    manager = JobManager()
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task = await _schedule(db, workspace.tenants[0].id, "Owned occurrence", kind)
        payload = {"source_ids": [vk_sources[0]]}
        first = await admit_legacy_source_job(kind, payload, agent_task_id=task, run_at=NOW)
        claim = JobClaim.capture(await manager.claim_job(first.id, now=NOW))
        with pytest.raises(TypeError, match="supersede_unfinished"):
            await manager.admit_source_job(kind, payload, agent_task_id=task, supersede_unfinished=True)
        with pytest.raises(PermissionError, match="retired_schedule_reference"):
            await manager.admit_source_job(kind, payload, agent_task_id=task)
        # Both the historical same-task comparison and a current manual
        # request must respect the running job and preserve its evidence.
        for submit, kwargs in ((admit_legacy_source_job, {"agent_task_id": task}), (manager.admit_source_job, {})):
            with pytest.raises(SourceJobBusy) as conflict:
                await submit(kind, payload, **kwargs)
            assert conflict.value.job.id == first.id and conflict.value.job.status == "running"
            async with async_session_maker() as db, db.begin():
                with pytest.raises(SourceJobBusy) as owned:
                    await submit(kind, payload, **kwargs, session=db)
                assert owned.value.job in db and owned.value.job is await db.get(Job, first.id)
        finished = await manager.mark_done(first.id, {"kept": True}, claim=claim)
        assert finished.acknowledgement == OutcomeAck.DONE
        async with async_session_maker() as db:
            assert list(await db.scalars(select(Job.id).where(Job.agent_task_id == task))) == [first.id]


@pytest.mark.parametrize(
    "method,kind",
    [
        ("enqueue", "digest"),
        ("enqueue", "collect"),
        ("enqueue", "analyze"),
        ("admit_source_job", "collect"),
        ("admit_source_job", "analyze"),
    ],
)
async def test_intact_schedule_cannot_authorize_new_queue_work(drill, workspace, vk_sources, method, kind):
    from app.models.managers.job_manager import JobManager
    from app.tasks.schedule_storage import ScheduleRetired

    tenant = workspace.tenants[0].id
    manager = JobManager()
    submit = getattr(manager, method)
    payload = {"source_ids": [vk_sources[0]]}
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            schedule = await _schedule(db, tenant, "Existing schedule", kind)
        with pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
            await submit(kind, payload, agent_task_id=schedule)
        async with async_session_maker() as db, db.begin():
            for reference in (schedule, 0, False):
                with pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
                    await submit(kind, payload, agent_task_id=reference, session=db)
            assert await db.scalar(select(Job.id).where(Job.tenant_id == tenant)) is None
            manual = await submit(kind, payload, agent_task_id=None, session=db)
            assert manual.agent_task_id is None and manual.tenant_id == tenant
        async with async_session_maker() as db:
            assert list(await db.scalars(select(Job.id).where(Job.tenant_id == tenant))) == [manual.id]


async def test_linked_inline_source_stops_before_claim_or_dispatch(drill, workspace, vk_sources):
    from datetime import datetime, timedelta, timezone

    from app.jobs.dispatcher import run_job_inline
    from app.tasks.schedule_storage import ScheduleRetired

    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            schedule = await _schedule(db, tenant, "Inline")
        with pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
            # The pre-fence comparison must never reach a live handler.
            await run_job_inline(
                "collect",
                {"source_ids": [vk_sources[0]]},
                agent_task_id=schedule,
                run_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
        async with async_session_maker() as db:
            assert await db.scalar(select(Job.id).where(Job.tenant_id == tenant)) is None


@pytest.mark.parametrize("method", ["admit", "collect", "analyze", "proposal"])
async def test_stale_schedule_cannot_create_work(drill, workspace, vk_sources, method):
    from app.models import BotAction
    from app.models.managers.job_manager import JobManager
    from tests.shared.maintenance_storage import contract_schedules

    tenant = workspace.tenants[0].id
    manager = JobManager()
    payload = {"source_ids": [vk_sources[0]]}
    proposal = dict(
        tenant_id=tenant,
        agent_task_id=71,
        origin="task",
        capability="synthetic.queue",
        target_ref="opaque",
        payload={"simulation": True},
        idempotency_key="synthetic-stale-reference",
        dry_run=True,
    )
    proposal["payload_hash"] = BotAction.objects.fingerprint(proposal)

    async def verify(db):
        with pytest.raises(PermissionError, match="retired_schedule_reference"):
            if method == "proposal":
                await BotAction.objects._insert_proposal(db, proposal)
            elif method == "admit":
                await manager.admit_source_job("collect", payload, agent_task_id=71, session=db)
            else:
                await manager.enqueue(method, payload, agent_task_id=71, session=db)
        assert await db.scalar(select(Job.id).where(Job.tenant_id == tenant)) is None
        assert await db.scalar(select(BotAction.id).where(BotAction.tenant_id == tenant)) is None
        # The caller can still enqueue native work in the same transaction.
        job = await manager.admit_source_job("analyze", payload, session=db)
        assert job.agent_task_id is None and job.tenant_id == tenant

    with workspace.scope():
        async with without_schedules(seal=True, sources=True):
            async with async_session_maker() as db:
                await verify(db)
                await db.rollback()
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await contract_schedules(db)
            with pytest.raises(PermissionError, match="retired_schedule_reference"):
                await manager.schedule_for_job(71, session=db)
            await verify(db)
            await point.rollback()
            schedule = await _schedule(db, tenant, "Restored")
            with pytest.raises(PermissionError, match="retired_schedule_reference"):
                await manager.admit_source_job("analyze", payload, agent_task_id=schedule, session=db)
            job = await admit_legacy_source_job("analyze", payload, agent_task_id=schedule, session=db)
            assert job.agent_task_id == schedule
            await db.rollback()


@pytest.mark.parametrize("case", ["foreign_task", "foreign_source", "relationship", "bool", "missing"])
async def test_scoped_action_history_import_rejects_invalid_origins(drill, workspace, vk_sources, case):
    from app.models import BotAction

    own, foreign = (row.id for row in workspace.tenants[:2])
    with workspace.scope():
        async with async_session_maker() as db:
            task = await _schedule(db, own, "Own")
            other = await _schedule(db, foreign, "Foreign")
            values = {"agent_task_id": task, "source_id": vk_sources[0]}
            if case == "foreign_task":
                values["agent_task_id"] = other
            elif case == "foreign_source":
                values["source_id"] = vk_sources[1]
            elif case == "relationship":
                values["source"] = await db.get(Source, vk_sources[1])
            elif case == "bool":
                values["agent_task_id"] = True
            else:
                values["agent_task_id"] = 2**31 - 1
            with pytest.raises(PermissionError, match="Action reference outside origin workspace"):
                await BotAction.objects.create(session=db, **values)
            assert not await BotAction.objects.exists(session=db)
            imported = await BotAction.objects.create(session=db, agent_task_id=task, source_id=vk_sources[0])
            assert (imported.tenant_id, imported.agent_task_id, imported.source_id) == (own, task, vk_sources[0])
            await db.rollback()
        assert not await BotAction.objects.exists()


@pytest.mark.parametrize(
    "operation",
    ["insert", "mixed", "attach", "detach", "filtered_attach", "filtered_detach"],
)
@pytest.mark.parametrize("generic", [True, False], ids=["generic", "registered"])
async def test_public_action_link_cannot_bypass_import_or_rewrite_history(drill, workspace, operation, generic):
    from app.models import BotAction
    from app.models.managers.base_manager import BaseManager

    manager = BaseManager(BotAction) if generic else BotAction.objects
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db:
            task = await _schedule(db, tenant, "Evidence")
            linked = await BotAction.objects.create(session=db, agent_task_id=task)
            manual = await manager.create(session=db, agent_task_id=None)
            assert await manager.bulk_create([{}, {"agent_task_id": None}], session=db) == 2
            if operation == "insert" and not generic:
                # A registered import is the sole documented exception to the generic link guard.
                assert linked.agent_task_id == task
            else:
                with pytest.raises(PermissionError, match="BotAction.agent_task_id"):
                    if operation == "insert":
                        await manager.create(session=db, agent_task_id=task)
                    elif operation == "mixed":
                        await manager.bulk_create([{}, {"agent_task_id": task}], session=db)
                    elif operation == "attach":
                        await manager.update_by_id(manual.id, session=db, agent_task_id=task)
                    elif operation == "detach":
                        await manager.update_by_id(linked.id, session=db, agent_task_id=None)
                    elif operation == "filtered_attach":
                        await manager.filter(session=db, id=manual.id).update(agent_task_id=task)
                    else:
                        await manager.filter(session=db, id=linked.id).update(agent_task_id=None)
            assert db.in_transaction()
            assert await manager.count(session=db) == 4
            assert (await manager.get(id=linked.id, session=db)).agent_task_id == task
            assert (await manager.get(id=manual.id, session=db)).agent_task_id is None
            await db.rollback()
        assert not await BotAction.objects.exists()


@pytest.mark.parametrize("field", ["tenant_id", "agent_task_id", "source_id", "agent_scenario_id", "analytics_id"])
async def test_invalid_action_import_stops_before_storage_or_locks(drill, workspace, field):
    from app.models import BotAction
    from tests.shared.maintenance_storage import observed_schedule_imports

    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task = await _schedule(db, tenant, "Historical")
            values = {"agent_task_id": task, field: float(tenant) if field == "tenant_id" else True}
            with observed_schedule_imports() as imports, observed_sql() as queries:
                with pytest.raises(PermissionError, match="Action (origin workspace|reference outside)"):
                    await BotAction.objects.create(session=db, **values)
                assert queries == [] and imports == []
            assert not await BotAction.objects.exists(session=db)
            assert (await BotAction.objects.create(session=db, agent_task_id=task)).agent_task_id == task
            await db.rollback()


async def test_action_history_import_requires_an_explicit_workspace_in_bypass(drill, workspace):
    from app.core.tenant_context import tenant_scope
    from app.models import BotAction

    tenant = workspace.tenants[0].id
    with tenant_scope(bypass=True):
        async with async_session_maker() as db:
            task = await _schedule(db, tenant, "Scoped")
            for invalid in (None, True, 2**31):
                with pytest.raises(PermissionError, match="Action origin workspace required"):
                    await BotAction.objects.create(session=db, tenant_id=invalid, agent_task_id=task)
            assert not await BotAction.objects.exists(session=db)
            imported = await BotAction.objects.create(session=db, tenant_id=tenant, agent_task_id=task)
            assert (imported.tenant_id, imported.agent_task_id) == (tenant, task)
            await db.rollback()


async def test_action_import_refuses_concurrent_schedule_removal_without_losing_the_transaction(drill, workspace):
    import asyncio

    from sqlalchemy import text

    from app.models import BotAction

    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task = await _schedule(db, tenant, "Retiring")

        async with async_session_maker() as removing, async_session_maker() as writer:
            await removing.delete(await removing.get(AgentTask, task))
            await removing.flush()
            pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            transaction = writer.get_transaction()

            async def import_history():
                with pytest.raises(PermissionError, match="Action reference outside origin workspace"):
                    await BotAction.objects.create(session=writer, agent_task_id=task)

            async with asyncio.TaskGroup() as group:
                group.create_task(import_history())
                # Commit only after this exact writer is blocked by this removal.
                blocked = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
                async with asyncio.timeout(5):
                    while not await removing.scalar(blocked, {"pid": pid}):
                        await asyncio.sleep(0.01)
                await removing.commit()
            assert transaction is not None and writer.get_transaction() is transaction
            assert not await BotAction.objects.exists(session=writer)
            manual = await BotAction.objects.create(session=writer)
            assert manual.agent_task_id is None
            await writer.rollback()
        assert not await BotAction.objects.exists()


async def test_action_history_import_across_retirement_and_reversal(drill, workspace):
    from app.models import BotAction
    from tests.shared.maintenance_storage import contract_schedules, observed_schedule_imports

    async def refused(db):
        with pytest.raises(PermissionError, match="retired_schedule_reference"):
            await BotAction.objects.create(session=db, agent_task_id=71)
        assert not await BotAction.objects.exists(session=db)
        manual = await BotAction.objects.create(session=db)
        assert manual.agent_task_id is None

    with workspace.scope():
        async with without_schedules(seal=True, sources=True):
            async with async_session_maker() as db:
                await refused(db)
                await db.rollback()
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await contract_schedules(db)
            await refused(db)
            await point.rollback()
            task = await _schedule(db, workspace.tenants[0].id, "Restored")
            with observed_schedule_imports() as imports:
                imported = await BotAction.objects.create(session=db, agent_task_id=task)
            assert not imports
            assert imported.agent_task_id == task
            await db.rollback()
        assert not await BotAction.objects.exists()


async def test_unlinked_proposal_survives_handback(drill, workspace, vk_sources):
    from app.agent.toolset.actions import action_send
    from app.models import BotAction

    proposal = dict(
        idempotency_key="synthetic-manual-action",
        origin="manual",
        source_id=vk_sources[0],
        capability="synthetic.queue",
        target_ref="opaque",
        payload={"simulation": True},
    )
    with workspace.scope():
        async with without_schedules(seal=True, sources=True):
            action, created = await BotAction.objects.propose(**proposal)
            assert created and action.dry_run and action.agent_task_id is None
            with observed_sql() as statements:
                result = await action_send(action.id)
            assert result["success"] and result["preview_only"] and result["payload"] == action.payload
            assert not any("agent_tasks" in sql or "legacy_task_ids" in sql for sql in statements)
            with pytest.raises(PermissionError, match="retired_schedule_reference"):
                await BotAction.objects.propose(**proposal, agent_task_id=71)
        replay, created = await BotAction.objects.propose(**proposal)
        assert not created and replay.id == action.id and replay.payload_hash == action.payload_hash
        with pytest.raises(PermissionError, match="outside origin workspace"):
            await BotAction.objects.propose(**{**proposal, "source_id": vk_sources[1]})


async def test_live_task_proposal_checks_workspace_and_replays_once(drill, workspace):
    from app.models import BotAction

    async with async_session_maker() as db, db.begin():
        schedule = await _schedule(db, workspace.tenants[0].id, "Live")

    proposal = dict(
        idempotency_key="synthetic-task-action",
        agent_task_id=schedule,
        origin="task",
        capability="synthetic.queue",
        target_ref="opaque",
        payload={"simulation": True},
    )
    with workspace.scope(1), pytest.raises(PermissionError, match="outside origin workspace"):
        await BotAction.objects.propose(**proposal)
    with workspace.scope():
        action, created = await BotAction.objects.propose(**proposal)
        assert created and action.dry_run and action.agent_task_id == schedule
        replay, created = await BotAction.objects.propose(**proposal)
        assert not created and replay.id == action.id and replay.origin_snapshot["agent_task_id"] == schedule


@pytest.mark.parametrize("identity", [False, True, 0, -1, 2**31, 1.0, "1"])
async def test_action_guard_rejects_malformed_link_before_sql(drill, workspace, identity):
    from types import SimpleNamespace

    from app.services.social.guards import guards_checker

    with workspace.scope(), observed_sql() as statements:
        action = SimpleNamespace(tenant_id=workspace.tenants[0].id, agent_task_id=identity)
        assert not (await guards_checker.check_for_action(action))[0]
        assert statements == []


@pytest.mark.parametrize("snapshot", [{"agent_task_id": 2}, {"agent_task_id": True}, {"agent_task_id": None}, []])
async def test_action_guard_rejects_inconsistent_origin_before_sql(drill, workspace, snapshot):
    from types import SimpleNamespace

    from app.services.social.guards import guards_checker

    with workspace.scope(), observed_sql() as statements:
        action = SimpleNamespace(tenant_id=workspace.tenants[0].id, agent_task_id=1, origin_snapshot=snapshot)
        assert not (await guards_checker.check_for_action(action))[0]
        assert statements == []


async def test_action_guard_rejects_invisible_schedule_and_unscoped_reads(drill, workspace):
    from types import SimpleNamespace

    from app.core.tenant_context import tenant_scope
    from app.services.social.guards import guards_checker

    own, foreign = (t.id for t in workspace.tenants)
    async with async_session_maker() as db, db.begin():
        schedule = await _schedule(db, own, "Scoped")
    action = SimpleNamespace(tenant_id=own, agent_task_id=schedule)
    with workspace.scope():
        assert await guards_checker.check_for_action(action) == (True, None)
        missing = SimpleNamespace(tenant_id=own, agent_task_id=2**31 - 1)
        assert not (await guards_checker.check_for_action(missing))[0]
    with workspace.scope(1):
        assert not (await guards_checker.check_for_action(action))[0]
        foreign_link = SimpleNamespace(tenant_id=foreign, agent_task_id=schedule)
        assert not (await guards_checker.check_for_action(foreign_link))[0]
    with tenant_scope(bypass=True):
        assert not (await guards_checker.check_for_action(foreign_link))[0]


async def test_action_guard_reads_only_live_limits(drill, workspace):
    from types import SimpleNamespace

    from app.services.social.guards import guards_checker
    from tests.shared.maintenance_storage import observed_schedule_imports

    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task = await _schedule(db, workspace.tenants[0].id, "Existing")
        with observed_schedule_imports() as imports, observed_sql() as statements:
            assert await guards_checker.check_for_action(SimpleNamespace(agent_task_id=task)) == (True, None)
        assert not imports
        (query,) = [s for s in statements if "FROM t12_drill.agent_tasks" in s]
        assert "rate_limit_per_hour" in query and "cooldown_seconds" in query and "tenant_id" in query
        assert "payload" not in query and "agent_task_sources" not in query and "cron_expr" not in query


@pytest.mark.parametrize("origin", ["neither", "source", "scenario", "both"])
@pytest.mark.parametrize("budget", ["hourly", "cooldown"])
async def test_action_preview_honors_schedule_even_with_optional_origins(drill, workspace, vk_sources, origin, budget):
    from app.agent.toolset.actions import action_send
    from app.models import BotAction
    from app.types import BotActionStatus

    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            schedule = await _schedule(db, tenant, "Limited")
            other = await _schedule(db, tenant, "Separate")
            scenario = AgentScenario(tenant_id=tenant, name="Scenario", is_active=True)
            db.add(scenario)
            limit = {"rate_limit_per_hour": 1} if budget == "hourly" else {"cooldown_seconds": 3600}
            await db.execute(update(AgentTask).where(AgentTask.id.in_([schedule, other])).values(**limit))
        values = dict(
            origin="task",
            capability="synthetic.queue",
            target_ref="opaque",
            payload={"text": "PRIVATE-EVIDENCE"},
            source_id=vk_sources[0] if origin in {"source", "both"} else None,
            agent_scenario_id=scenario.id if origin in {"scenario", "both"} else None,
        )
        action, created = await BotAction.objects.propose(**values, idempotency_key="limited", agent_task_id=schedule)
        assert created
        second, _ = await BotAction.objects.propose(**values, idempotency_key="separate", agent_task_id=other)
        await BotAction.objects.create(agent_task_id=schedule, status=BotActionStatus.EXECUTED)
        with observed_sql() as statements:
            blocked = await action_send(action.id)
            allowed = await action_send(second.id)
        assert blocked["code"] == "guards_blocked" and not blocked["success"] and "PRIVATE" not in str(blocked)
        assert allowed["success"] and allowed["preview_only"] and allowed["dry_run"]
        assert allowed["payload"] == values["payload"]
        assert ("result" in allowed) is (origin == "both")
        assert not any(sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE")) for sql in statements)
        replay, created = await BotAction.objects.propose(**values, idempotency_key="limited", agent_task_id=schedule)
        assert not created and replay.id == action.id and replay.status == BotActionStatus.PENDING
        assert replay.origin_snapshot == action.origin_snapshot and replay.payload_hash == action.payload_hash
        assert replay.attempts == 0 and replay.confirmed_at is None and replay.result is None


@pytest.mark.parametrize("reference", ["source", "scenario", "schedule"])
async def test_action_preview_rejects_foreign_origin(drill, workspace, vk_sources, reference):
    from sqlalchemy.orm import selectinload

    from app.agent.toolset.actions import action_send
    from app.core.permissions import PermissionDeniedError, permission_scope, platform_request_scope
    from app.core.tenant_context import tenant_scope
    from app.models import BotAction, PlatformRole, User
    from app.types import PlatformRoleType

    own, foreign = (t.id for t in workspace.tenants)
    # Reproduce historical single-column FKs. The current proposal writer refuses these links.
    async with async_session_maker() as db, db.begin():
        scenario = AgentScenario(tenant_id=foreign if reference == "scenario" else own, name="Historical")
        db.add(scenario)
        await db.flush()
        action = BotAction(
            tenant_id=own,
            agent_task_id=await _schedule(db, foreign, "Foreign") if reference == "schedule" else None,
            agent_scenario_id=None if reference == "source" else scenario.id,
            source_id=None if reference == "scenario" else vk_sources[int(reference == "source")],
            payload={"text": "PRIVATE-EVIDENCE"},
        )
        db.add(action)
        member = await db.get(User, workspace.user.id, options=[selectinload(User.role)])
        operator = await db.get(User, workspace.other_user.id)
        operator.role = await db.scalar(select(PlatformRole).filter_by(codename=PlatformRoleType.SUPERUSER.value))
    with workspace.scope():
        result = await action_send(action.id)
        assert not result["success"] and "PRIVATE" not in str(result)
        assert (await action_send(action.id, dry_run=False))["code"] == "live_action_disabled"
    # Bypass uses platform roles, independent of workspace membership.
    with tenant_scope(bypass=True), platform_request_scope():
        with permission_scope(member), pytest.raises(PermissionDeniedError):
            await action_send(action.id)
        with permission_scope(operator):
            cross_scope = await action_send(action.id)
            assert not cross_scope["success"] and "PRIVATE" not in str(cross_scope)


async def test_action_preview_preserves_issued_origin_after_fk_removal(drill, workspace):
    from app.agent.toolset.actions import action_send
    from app.models import BotAction

    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task = await _schedule(db, workspace.tenants[0].id, "Removed")
        action, _ = await BotAction.objects.propose(
            origin="task",
            idempotency_key="issued",
            agent_task_id=task,
            capability="synthetic.queue",
            target_ref="opaque",
            payload={"text": "PRIVATE-EVIDENCE"},
        )
        assert (await action_send(action.id))["success"]
        async with async_session_maker() as db, db.begin():
            await db.delete(await db.get(AgentTask, task))
        retained = await BotAction.objects.get(id=action.id)
        assert retained.agent_task_id is None and retained.origin_snapshot["agent_task_id"] == task
        with observed_sql() as statements:
            result = await action_send(action.id)
        assert not result["success"] and result["code"] == "guards_blocked" and "PRIVATE" not in str(result)
        assert not any("agent_tasks" in sql or "legacy_task_ids" in sql for sql in statements)
        assert (await BotAction.objects.get(id=action.id)).origin_snapshot == action.origin_snapshot


@pytest.mark.parametrize("identity", [False, True, 0, -1, 2**31, 1.0, "1"])
@pytest.mark.parametrize("consumer", ["collect", "analyze"])
async def test_invalid_schedule_stops_before_job_inputs(drill, workspace, monkeypatch, identity, consumer):
    from unittest.mock import AsyncMock

    from app.jobs import handlers

    resolve = AsyncMock(side_effect=AssertionError("Invalid schedule expanded its source scope"))
    monkeypatch.setattr(handlers, "_resolve_sources", resolve)
    handler = handlers.handle_collect if consumer == "collect" else handlers.handle_analyze
    with workspace.scope(), observed_sql() as statements:
        with pytest.raises(ValueError, match="invalid_job_schedule_id"):
            await handler({"agent_task_id": identity, "dry_run": True})
        resolve.assert_not_awaited()
        assert statements == []


@pytest.mark.parametrize("bypass", [False, True])
async def test_job_schedule_miss_never_reads_foreign_payload(drill, workspace, vk_sources, bypass):
    from app.core.tenant_context import tenant_scope
    from app.jobs.handlers import _load_task

    tenant, foreign = (row.id for row in workspace.tenants)
    async with async_session_maker() as db, db.begin():
        other = await _schedule(db, foreign, "Hidden")
    with tenant_scope(tenant, bypass=bypass), observed_sql() as statements:
        with pytest.raises(ValueError, match="belongs to workspace"):
            await _load_task(other)
        reads = [s for s in statements if "FROM t12_drill.agent_tasks" in s]
        assert reads and all("tenant_id" in sql.partition("WHERE")[2] or "payload" not in sql for sql in reads)
        assert sum("FROM pg_trigger" in sql for sql in statements) == 1
        assert not any("FROM t12_drill.social_sources" in sql for sql in statements)
    with workspace.scope():
        missing = await _load_task(2**31 - 1)
        assert missing is None
        assert [s.id for s in await _resolve_sources(missing, {"source_ids": [vk_sources[0]]})] == [vk_sources[0]]


async def test_job_schedule_needs_a_selected_workspace(drill, workspace):
    from app.core.tenant_context import TenantContextError, tenant_scope
    from app.jobs.handlers import _load_task

    async with async_session_maker() as db, db.begin():
        own = await _schedule(db, workspace.tenants[0].id, "Selected only")
    with tenant_scope(bypass=True), observed_sql() as statements:
        assert await _load_task(None) is None
        with pytest.raises(TenantContextError):
            await _load_task(own)
        assert statements == []


@pytest.mark.parametrize("consumer", ["job", "stage"])
async def test_retirement_precedes_execution_model_import(drill, workspace, consumer):
    from types import SimpleNamespace

    from app.jobs.handlers import _load_task
    from app.services.task_pipeline import _authorized_task
    from tests.shared.maintenance_storage import observed_schedule_imports

    with workspace.scope():
        async with without_schedules(seal=True, sources=True):
            with observed_schedule_imports() as imports, observed_sql() as statements:
                with pytest.raises(PermissionError, match="retired_schedule_reference"):
                    if consumer == "job":
                        await _load_task(71)
                    else:
                        await _authorized_task(
                            SimpleNamespace(id=71, tenant_id=workspace.tenants[0].id), {}, stage="collect"
                        )
                assert imports == []
                assert not any("FROM t12_drill.agent_tasks" in sql for sql in statements)


@pytest.mark.parametrize(
    "field, value",
    [
        ("agent_task_id", 0),
        ("agent_task_id", -1),
        ("agent_task_id", 2**31),
        ("job_id", 0),
        ("job_id", 2**31),
        ("attempts", 0),
        ("attempts", 2**31),
        ("_trusted_initiated_by_user_id", False),
        ("_trusted_initiated_by_user_id", 2**31),
        ("version", True),
        ("task_id", True),
        ("task_id", 1.0),
    ],
)
async def test_pipeline_refuses_invalid_claim_before_sql(drill, workspace, field, value):
    from app.services.task_pipeline import execute_task_pipeline

    snapshot = {"version": 1, "task_id": 1}
    payload = {"agent_task_id": 1, "job_id": 1, "attempts": 1, "_effective_snapshot": snapshot}
    if field in snapshot:
        snapshot[field] = value
        error = "pipeline_admission_snapshot_missing"
    else:
        payload[field] = value
        error = "pipeline_job_identity_invalid"
        if field == "agent_task_id":
            snapshot["task_id"] = value
    with workspace.scope(), observed_sql() as statements:
        with pytest.raises(ValueError, match=error):
            await execute_task_pipeline(payload)
        assert statements == []


@pytest.mark.parametrize("field", ["version", "task_id", "job_id"])
async def test_pipeline_receipt_distinguishes_boolean_from_one(field):
    from app.services.task_pipeline import PipelineReviewRequired, _valid_checkpoint

    receipt = {"version": 1, "job_id": 1, "task_id": 1, "attempt": 1, "stages": {}}
    receipt[field] = True
    with pytest.raises(PipelineReviewRequired, match="pipeline_checkpoint_invalid_requires_review"):
        _valid_checkpoint(receipt, job_id=1, task_id=1)


@pytest.mark.parametrize("change", ["foreign", "wrong_launch", "stale_attempt", "not_once"])
async def test_stage_only_reads_scoped_launch_state(drill, workspace, change):
    from types import SimpleNamespace

    from app.services.task_pipeline import _authorized_task

    tenant, foreign = (row.id for row in workspace.tenants)
    owner = foreign if change == "foreign" else tenant
    async with async_session_maker() as db, db.begin():
        task_id = await _schedule(db, owner, "One shot", "analyze")
        row = await db.get(AgentTask, task_id)
        row.is_active = False
        job = Job(
            tenant_id=owner,
            agent_task_id=task_id,
            job_type="analyze",
            payload={},
            status="running",
            run_at=NOW,
            started_at=NOW,
            attempts=2,
        )
        db.add(job)
        await db.flush()
        row.launch_job_id = job.id
        job_id = job.id
    task = SimpleNamespace(id=task_id, tenant_id=tenant)
    payload = {
        "agent_task_id": task_id,
        "job_id": job_id + int(change == "wrong_launch"),
        "attempts": 1 if change == "stale_attempt" else 2,
        "_effective_snapshot": {"once": change != "not_once"},
    }
    with workspace.scope(), observed_sql() as statements:
        with pytest.raises(PermissionError, match="pipeline_task_inactive"):
            await _authorized_task(task, payload, stage="analyze")
        (query,) = [s for s in statements if "FROM t12_drill.agent_tasks" in s]
        assert "tenant_id" in query.partition("WHERE")[2]
        assert "is_active" in query and "cron_expr" in query and "launch_job_id" in query
        assert "payload" not in query and "trigger_config" not in query and "agent_task_sources" not in query
        assert any("FROM t12_drill.jobs" in s for s in statements) == (change == "stale_attempt")


@pytest.mark.parametrize("consumer", ["collect", "analyze", "stage", "preview"])
async def test_retired_reference_stops_before_source_resolution(drill, workspace, monkeypatch, consumer):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.jobs import handlers
    from app.services.social.guards import guards_checker
    from app.services.task_pipeline import _authorized_task

    resolve = AsyncMock(side_effect=AssertionError("Stale job reached source resolution"))
    monkeypatch.setattr(handlers, "_resolve_sources", resolve)
    stale = SimpleNamespace(id=71, tenant_id=workspace.tenants[0].id, agent_task_id=71)
    with workspace.scope():
        async with without_schedules(seal=True, sources=True):
            if consumer == "preview":
                assert await guards_checker.check_for_action(stale) == (False, "retired_schedule_reference")
                assert await guards_checker.check_for_action(SimpleNamespace(agent_task_id=None)) == (True, None)
            else:
                with pytest.raises(PermissionError, match="retired_schedule_reference"):
                    if consumer == "stage":
                        await _authorized_task(stale, {}, stage="analyze")
                    else:
                        handler = handlers.handle_collect if consumer == "collect" else handlers.handle_analyze
                        await handler({"agent_task_id": stale.id, "dry_run": True})
            assert await handlers._load_task(None) is None
        resolve.assert_not_awaited()
        assert await handlers._load_task(stale.id) is None


async def test_schedule_handback_prefetch_scope_and_limits(drill, workspace, vk_sources):
    from types import SimpleNamespace

    from app.jobs.handlers import _load_task
    from app.services.social.guards import guards_checker

    tenant, foreign = (row.id for row in workspace.tenants)
    with workspace.scope():
        async with without_schedules():
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await _load_task(71)
        async with async_session_maker() as db, db.begin():
            own = await _schedule(db, tenant, "Own")
            other = await _schedule(db, foreign, "Other")
            await db.execute(update(AgentTask).where(AgentTask.id == own).values(rate_limit_per_hour=0))
            await db.execute(agent_task_sources.insert().values(agent_task_id=own, source_id=vk_sources[0]))
        restored = await _load_task(own)
        assert restored.agent_scenario is None
        assert [source.id for source in restored.sources if source.platform] == [vk_sources[0]]
        with pytest.raises(ValueError, match="belongs to workspace"):
            await _load_task(other)
        allowed, reason = await guards_checker.check_for_action(SimpleNamespace(agent_task_id=own))
        assert not allowed and "Rate limit exceeded" in reason


async def test_link_projection_preserves_order_and_visibility_across_restore(drill, workspace, vk_sources):
    from sqlalchemy import event

    from app.core.database import async_engine
    from app.tasks.schedule_storage import ScheduleRetired

    tenant, foreign = (row.id for row in workspace.tenants)
    shared, other = vk_sources
    with workspace.scope():
        async with without_schedules(seal=True, sources=True):
            with pytest.raises(ScheduleRetired):
                await get_schedule_sources(71)
            with pytest.raises(ScheduleRetired):
                await add_schedule_sources(71, [shared])
        async with without_schedules():
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await get_schedule_sources(71)
        async with async_session_maker() as db, db.begin():
            own = await _schedule(db, tenant, "Own")
            empty = await _schedule(db, tenant, "Empty")
            hidden = await _schedule(db, foreign, "Foreign")
            lane = await _lane(db, workspace, shared, owner_task_id=own)
            await db.execute(
                agent_task_sources.insert(),
                [
                    {"agent_task_id": own, "source_id": lane},
                    {"agent_task_id": own, "source_id": shared},
                    {"agent_task_id": hidden, "source_id": other},
                ],
            )
        statements = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            if "t12_drill.agent_tasks " in statement:
                statements.append(statement)

        event.listen(async_engine.sync_engine, "before_cursor_execute", capture)
        try:
            assert await get_schedule_sources(own) == sorted([shared, lane])
        finally:
            event.remove(async_engine.sync_engine, "before_cursor_execute", capture)
        assert len(statements) == 1
        assert "agent_task_sources" in statements[0] and "payload" not in statements[0]
        assert await get_schedule_sources(empty) == []
        assert await get_schedule_sources(hidden) == []
    with workspace.scope(1):
        assert await get_schedule_sources(hidden) == [other]
        assert await get_schedule_sources(own) == []


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("field", ["tenant", "agent_scenario", "sources"])
async def test_schedule_scalar_writes_reject_relationships(drill, workspace, vk_sources, operation, field):
    tenant, shared = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task = await _schedule(db, tenant, "Linked")
            await db.execute(agent_task_sources.insert().values(agent_task_id=task, source_id=shared))
            job = Job(tenant_id=tenant, agent_task_id=task, job_type="collect", status="pending", run_at=NOW)
            scenario = AgentScenario(tenant_id=tenant, name="Synthetic", base_prompt="Synthetic only")
            db.add_all([job, scenario])
            await db.flush()
            values = {
                "tenant": await db.get(Tenant, tenant),
                "agent_scenario": scenario,
                "sources": [await db.get(Source, shared)] if operation == "create" else [],
            }
            with pytest.raises(ValueError, match="AgentTask relationships"):
                if operation == "create":
                    await ScheduleCommands().reject_create(
                        name="Other", job_type="collect", cron_expr="@once", session=db, **{field: values[field]}
                    )
                else:
                    await ScheduleCommands().stop(task, session=db, **{field: values[field]})

        assert not await schedule_rows.filter(name="Other").exists()
        row = await _loaded(task)
        assert (row.tenant_id, row.agent_scenario_id) == (tenant, None)
        assert [source.id for source in row.sources] == [shared]
        assert (await Job.objects.get(id=job.id)).agent_task_id == task


async def test_source_edits_validate_before_replacing_or_invalidating(drill, workspace, vk_sources):
    """Exercise the real workspace lock, owner check, pending job and caller transaction."""
    tenant, foreign = (row.id for row in workspace.tenants)
    shared, other = vk_sources
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task = await _schedule(db, tenant, "Linked")
            owner = await _schedule(db, tenant, "Other owner")
            hidden = await _schedule(db, foreign, "Hidden")
            lane = await _lane(db, workspace, shared, owner_task_id=owner)
            own_lane = await _lane(db, workspace, shared, external_id="linked-lane", owner_task_id=task)
            await db.execute(agent_task_sources.insert().values(agent_task_id=task, source_id=shared))
            pending = Job(
                tenant_id=tenant, agent_task_id=task, job_type="collect", payload={}, status="pending", run_at=NOW
            )
            db.add(pending)

        for invalid in (True, str(shared), 0, -1, 2147483647, other, lane):
            with pytest.raises(ValueError):
                await LegacySourceLinks().set_sources(task, [shared, invalid])
            with pytest.raises(ValueError):
                await add_schedule_sources(task, [own_lane, invalid])
        with pytest.raises(ValueError, match="task-owned"):
            await add_schedule_sources(task, [lane])
        assert await LegacySourceLinks().set_sources(hidden, [shared]) == 0
        assert await LegacySourceLinks().set_sources(task, [shared, shared]) == 1
        assert await add_schedule_sources(hidden, [shared]) == 0
        assert await add_schedule_sources(task, []) == 0
        assert await add_schedule_sources(task, [shared]) == 1
        assert await get_schedule_sources(task) == [shared]

        async with async_session_maker() as db:
            assert await add_schedule_sources(task, [shared, own_lane, own_lane], session=db) == 2
            assert await get_schedule_sources(task, session=db) == sorted([shared, own_lane])
            assert await db.get(Job, pending.id) is None
            await db.rollback()
        assert await get_schedule_sources(task) == [shared]

        async with async_session_maker() as db:
            assert await db.get(Job, pending.id) is not None
            assert await LegacySourceLinks().set_sources(task, [own_lane, own_lane], session=db) == 1
            assert await get_schedule_sources(task, session=db) == [own_lane]
            assert await db.scalar(select(Job.id).where(Job.id == pending.id)) is None
            await db.rollback()
        assert await get_schedule_sources(task) == [shared]
        async with async_session_maker() as db:
            assert await db.get(Job, pending.id) is not None
        assert await add_schedule_sources(task, [own_lane, own_lane]) == 1
        assert await get_schedule_sources(task) == sorted([shared, own_lane])
        async with async_session_maker() as db:
            assert await db.get(Job, pending.id) is None


@pytest.mark.parametrize("change", ["overflow", "assigned", "detached"])
async def test_worker_refuses_invalid_or_newly_private_source(drill, workspace, vk_sources, change):
    import asyncio

    from sqlalchemy import text

    from app.models.planner.legacy import LegacyTaskId
    from app.services.planner.legacy_migration import AGENT_NAMESPACE
    from tests.shared.legacy_source_links import seed_source_links

    tenant = workspace.tenants[0].id
    shared = vk_sources[0]
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task = await _schedule(db, tenant, "Linked")
            owner = await _schedule(db, tenant, "Other owner")
            linked = await _lane(db, workspace, shared, owner_task_id=task)
            await seed_source_links(db, task, [linked])
            await seed_legacy_mirror(db, await db.get(AgentTask, task), owner_user_id=workspace.user.id)
            pending = Job(
                tenant_id=tenant, agent_task_id=task, job_type="collect", payload={}, status="pending", run_at=NOW
            )
            db.add(pending)

        evidence = select(LegacyTaskId.__table__).filter_by(
            tenant_id=tenant, legacy_namespace=AGENT_NAMESPACE, legacy_id=task
        )

        async def unchanged(session):
            assert await get_schedule_sources(task, session=session) == [linked]
            assert await session.scalar(select(Job.status).filter_by(id=pending.id, agent_task_id=task)) == "pending"
            assert (await session.execute(evidence)).one() == before

        async with async_session_maker() as writer:
            cached = await writer.get(Source, shared)
            assert cached.owner_task_id is None and not cached.lane_private
            before = (await writer.execute(evidence)).one()
            assert before.details["source_ids"] == [linked]
            transaction = writer.get_transaction()
            if change == "overflow":
                with pytest.raises(ValueError, match="Invalid source IDs"):
                    await add_schedule_sources(task, [shared, 2_147_483_648], session=writer)
            else:
                pid = await writer.scalar(text("SELECT pg_backend_pid()"))

                async def attempt():
                    with pytest.raises(ValueError, match="task-owned"):
                        await add_schedule_sources(task, [linked, shared], session=writer)

                async with async_session_maker() as assigning:
                    lane = await Source.objects.update_by_id(shared, session=assigning, owner_task_id=owner)
                    if change == "detached":
                        lane = await Source.objects.update_by_id(shared, session=assigning, owner_task_id=None)
                        assert lane.owner_task_id is None and not lane.is_active
                    assert lane.lane_private
                    async with asyncio.TaskGroup() as group:
                        group.create_task(attempt())
                        blocked = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
                        async with asyncio.timeout(5):
                            while not await assigning.scalar(blocked, {"pid": pid}):
                                await asyncio.sleep(0.01)
                        assert cached.owner_task_id is None and not cached.lane_private
                        await assigning.commit()
            assert transaction is not None and writer.get_transaction() is transaction
            await unchanged(writer)
            await writer.rollback()
        async with async_session_maker() as fresh:
            await unchanged(fresh)


@pytest.mark.parametrize("operation", ["create", "update", "read", "link"])
async def test_retired_source_operations_stop_before_historical_imports(drill, workspace, vk_sources, operation):
    from app.tasks.schedule_storage import ScheduleRetired
    from tests.shared.maintenance_storage import observed_schedule_imports

    shared = vk_sources[0]
    with workspace.scope():
        async with without_schedules(seal=True, sources=True), async_session_maker() as db:
            fields = await _source_fields(db, shared, "sealed")
            transaction = db.get_transaction()
            with observed_schedule_imports(managers=True) as imports, pytest.raises(ScheduleRetired):
                if operation == "create":
                    await Source.objects.create(session=db, owner_task_id=71, **fields)
                elif operation == "update":
                    await Source.objects.update_by_id(shared, session=db, owner_task_id=71)
                elif operation == "read":
                    await get_schedule_sources(71, session=db)
                else:
                    await add_schedule_sources(71, [shared], session=db)
            assert imports == []
            assert db.get_transaction() is transaction and transaction.is_active
            assert not (await db.get(Source, shared)).lane_private


async def test_source_links_after_committed_contraction_and_restore(drill, workspace, vk_sources):
    import os

    from app.tasks.schedule_storage import ScheduleRetired
    from tests.shared.maintenance_storage import committed_contraction, observed_schedule_imports

    if not os.getenv("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires a named disposable clone")
    shared = vk_sources[0]
    with workspace.scope():
        async with committed_contraction(), async_session_maker() as db:
            with observed_schedule_imports(managers=True) as imports:
                with pytest.raises(ScheduleRetired):
                    await get_schedule_sources(71, session=db)
                with pytest.raises(ScheduleRetired):
                    await add_schedule_sources(71, [shared], session=db)
                with pytest.raises(ScheduleRetired):
                    await Source.objects.update_by_id(shared, session=db, owner_task_id=71)
                assert await Source.objects.update_by_id(shared, session=db, name="Ordinary edit")
            assert imports == []
            await db.rollback()
        async with async_session_maker() as db:
            owner = await _schedule(db, workspace.tenants[0].id, "Restored")
            assert await add_schedule_sources(owner, [shared], session=db) == 1
            assert await get_schedule_sources(owner, session=db) == [shared]
            await db.rollback()


async def test_detached_link_stops_projection_and_addition_before_pending_cleanup(drill, workspace, vk_sources):
    from tests.shared.legacy_source_links import seed_source_links

    shared = vk_sources[0]
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db:
            task = await _schedule(db, tenant, "Stale selection")
            lane = await _lane(db, workspace, shared, owner_task_id=task)
            await seed_source_links(db, task, [lane])
            pending = Job(tenant_id=tenant, agent_task_id=task, job_type="collect", status="pending", run_at=NOW)
            db.add(pending)
            await db.flush()
            await Source.objects.update_by_id(lane, session=db, owner_task_id=None)
            with pytest.raises(ValueError, match="unavailable"):
                await get_schedule_sources(task, session=db)
            with pytest.raises(ValueError, match="unavailable"):
                await add_schedule_sources(task, [shared], session=db)
            links = agent_task_sources.c
            assert list(await db.scalars(select(links.source_id).where(links.agent_task_id == task))) == [lane]
            assert await db.scalar(select(Job.status).filter_by(id=pending.id)) == "pending"
            await db.rollback()


@pytest.mark.parametrize("identity", [True, "1", -1, 2**31])
async def test_link_identity_is_validated_before_sql(drill, workspace, identity):
    with workspace.scope(), observed_sql() as queries:
        with pytest.raises(ValueError, match="Invalid task ID"):
            await get_schedule_sources(identity)
        with pytest.raises(ValueError, match="Invalid task ID"):
            await add_schedule_sources(identity, [])
    assert queries == []


@pytest.mark.parametrize("operation", ["create", "update", "read", "link"])
@pytest.mark.parametrize("scope", ["bypass", "numeric_alias", "missing", "overflow"])
async def test_source_owner_requires_real_workspace_before_storage(drill, workspace, vk_sources, operation, scope):
    from app.core.permissions import operator_permission_scope
    from app.core.tenant_context import TenantContextError, tenant_scope
    from tests.shared.maintenance_storage import observed_schedule_imports

    tenant, shared = workspace.tenants[0].id, vk_sources[0]
    selected = {"bypass": tenant, "numeric_alias": float(tenant), "missing": None, "overflow": 2**31}[scope]
    # Keep the trusted caller fixed while varying only the data selection.
    with operator_permission_scope(), tenant_scope(selected, bypass=scope == "bypass"):
        async with async_session_maker() as db:
            with observed_schedule_imports(managers=True) as imports, observed_sql() as sql:
                with pytest.raises(TenantContextError):
                    if operation == "create":
                        await Source.objects.create(session=db, owner_task_id=71)
                    elif operation == "update":
                        await Source.objects.update_by_id(shared, session=db, owner_task_id=71)
                    elif operation == "read":
                        await get_schedule_sources(71, session=db)
                    else:
                        await add_schedule_sources(71, [shared], session=db)
                assert not sql and not imports and not db.in_transaction()


@pytest.mark.parametrize("operation", ["create", "update"])
async def test_source_owner_locks_without_schedule_manager(drill, workspace, vk_sources, operation):
    from tests.shared.maintenance_storage import observed_schedule_imports

    tenant, shared = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        async with async_session_maker() as db:
            task = await _schedule(db, tenant, "Bound")
            fields = await _source_fields(db, shared, "admitted")
            with observed_schedule_imports(managers=True) as imports, observed_sql() as sql:
                if operation == "create":
                    lane = await Source.objects.create(session=db, owner_task_id=task, **fields)
                else:
                    lane = await Source.objects.update_by_id(shared, session=db, owner_task_id=task)
            assert lane.lane_private and lane.owner_task_id == task
            admission = next(
                i for i, q in enumerate(sql) if "FROM t12_drill.tenants " in q and "FOR NO KEY UPDATE" in q
            )
            owner = next(i for i, q in enumerate(sql) if "FROM t12_drill.agent_tasks " in q and "FOR UPDATE" in q)
            write = next(
                i
                for i, q in enumerate(sql)
                if q.startswith(("INSERT INTO t12_drill.social_sources ", "UPDATE t12_drill.social_sources "))
            )
            assert admission < owner < write
            assert not [name for name in imports if name.endswith("agent_task_manager")]
            await db.rollback()
        assert not (await Source.objects.get(id=shared)).lane_private
        assert not await Source.objects.exists(external_id="admitted")
