"""Staged analysis inputs shared across canonical and historical schedules."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.core.database import async_session_maker
from app.integrations.catalog.task_capabilities import ResourceKind
from app.integrations.task_resources import ResourceSelection
from app.jobs import progress
from app.jobs.claim_outcomes import JobClaim
from app.models import AgentScenario, AnalyzedContentReceipt, CollectedItem, Job, Source
from app.models.managers.job_manager import JobManager
from app.models.planner.task_run import TaskRun, TaskTrigger
from app.services.ai.analysis_context import analysis_fingerprint
from app.services.ai.dedup import item_hash
from app.services.ai.scenario_schema import compile_scenario_output
from app.services.execution_plan_contracts import Binding, ExecutionPlanError, map_social_plan
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_parameters import parse_collection_parameters
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service, validate_admissible_plan
from app.services.task_run_social import _read_sources, _retire_task_staged
from app.services.task_run_triggers import task_trigger_service
from tests.shared.legacy_enqueue import create_legacy_job
from tests.shared.legacy_source_links import seed_source_links
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import without_schedules
from tests.shared.vk_search_contracts import allow_phrase_search

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

CURRENT = "a" * 64
TARGETS = {"brands": ["Workshop"]}
FIXED = {"type": "fixed", "start": "2026-06-01", "end": "2026-06-30"}


async def _publish(tenant, source, *, scheduled=False, window=None, queries=None):
    scenario = await AgentScenario.objects.create(tenant_id=tenant, name="Pinned", base_prompt="Synthetic analysis")
    task = await task_service.create(CreateTask(title="Shared cache"))
    reader = {"name": "read", "operation": "social.cached", "bindings": ["cache"]}
    if queries:
        reader["parameters"] = {"collection": parse_collection_parameters({"queries": queries}), "window": window}
    elif window:
        reader["window"] = window
    plan = {
        "pay_with_own_account": True,
        "bindings": [
            {"name": "cache", "capability": "vk.posts.read", "resource_id": source, "vk_access": {"mode": "api"}}
        ],
        "steps": [
            reader,
            {
                "name": "analyze",
                "operation": "social.analyze",
                "inputs": {"posts": ["read"]},
                "scenario_id": scenario.id,
                "parameters": {"targets": TARGETS},
            },
        ],
    }
    if scheduled:
        plan["trigger"] = {"type": "schedule", "cron": "0 9 * * *", "timezone": "UTC"}
    ref = await execution_plan_service.publish(task.id, task.version, json.dumps(plan))
    if scheduled:
        await task_trigger_service.configure(
            task_id=task.id, revision=ref.revision, expected_version=ref.task_version, enabled=True
        )
    return task, ref, scenario


async def _stage(tenant, source, body, day="2026-06-30"):
    row = CollectedItem(
        tenant_id=tenant,
        source_id=source,
        platform="vk",
        external_id=body,
        text=body,
        published_at=datetime.fromisoformat(day).replace(tzinfo=timezone.utc),
    )
    row.content_hash = item_hash(row.as_agent_item())
    async with async_session_maker() as db, db.begin():
        db.add(row)
    return row.content_hash


async def _retire(tenant, source, *hashes):
    return await _retire_task_staged(
        source_id=source, tenant_id=tenant, completed_hashes=set(hashes), analysis_fingerprint=CURRENT
    )


async def _left(source):
    async with async_session_maker() as db:
        return set(await db.scalars(select(CollectedItem.content_hash).filter_by(source_id=source)))


async def _cover(tenant, source, scenario, digest):
    # Publication materializes the derived schema inside the pinned
    # scenario as well as passing the compiled contract to the analyzer.
    scenario.output_schema = compile_scenario_output(scenario).schema
    fingerprint = analysis_fingerprint(
        scenario, task_payload=TARGETS, output_schema=compile_scenario_output(scenario).schema
    )
    async with async_session_maker() as db, db.begin():
        # Durable exact coverage outlives the optional analytics and scenario links.
        db.add(
            AnalyzedContentReceipt(
                tenant_id=tenant,
                source_id=source,
                content_hash=digest,
                analysis_fingerprint=fingerprint,
                scenario_id=None,
                analytics_id=None,
            )
        )


async def test_wall_only_grants_cannot_publish_a_phrase_consumer(workspace, drill, vk_sources):
    with workspace.scope():
        with pytest.raises(ExecutionPlanError, match="^resource_unavailable$"):
            await _publish(workspace.tenants[0].id, vk_sources[0], scheduled=True, queries=["orchid"])


@pytest.fixture
def phrase_sources(vk_sources, monkeypatch):
    allow_phrase_search(monkeypatch)
    return vk_sources


@pytest.mark.parametrize("parked", [False, True])
async def test_enabled_consumer_keeps_only_its_matching_uncovered_rows(
    workspace, drill, phrase_sources, parked, caplog
):
    tenant, source = workspace.tenants[0].id, phrase_sources[0]
    with workspace.scope():
        task, _, scenario = await _publish(tenant, source, scheduled=True, window=FIXED, queries=["orchid"])
        inside = await _stage(tenant, source, "White orchid")
        outside = await _stage(tenant, source, "Late orchid", "2026-07-01")
        other = await _stage(tenant, source, "Rose")
        covered = await _stage(tenant, source, "Red orchid", "2026-06-01")
        await _cover(tenant, source, scenario, covered)
        async with async_session_maker() as db, db.begin():
            (await db.get(AgentScenario, scenario.id)).base_prompt = "Edited after publication"

        async def check():
            assert await _retire(tenant, source, inside, outside, other, covered) == 3
            assert await _left(source) == {inside}
            assert "task_staged_retirement_failed" not in caplog.text

        if parked:
            async with without_schedules(seal=True, sources=True):
                await check()
        else:
            await check()
        async with async_session_maker() as db, db.begin():
            trigger = await db.scalar(select(TaskTrigger).filter_by(task_id=task.id))
            trigger.enabled = False
            trigger.next_due_at = None
        assert await _retire(tenant, source, inside) == 1


@pytest.mark.parametrize("running", [False, True])
async def test_admission_preserves_rows_without_any_enabled_trigger(workspace, drill, vk_sources, running, caplog):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        task, ref, scenario = await _publish(tenant, source, window={"type": "rolling", "days": 1})
        admitted = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="shared")
        if running:
            assert await JobManager.claim_job(admitted.job_id)
        async with async_session_maker() as db:
            run = await db.get(TaskRun, admitted.run_id)
            assert run.status == ("running" if running else "pending")
        needed = await _stage(tenant, source, "Admitted", run.effective_at.date().isoformat())
        past = await _stage(tenant, source, "Outside admission", "2001-01-01")
        async with without_schedules(seal=True, sources=True):
            assert await _retire(tenant, source, needed, past) == 1
            assert await _left(source) == {needed}
            assert "task_staged_retirement_failed" not in caplog.text
        assert await _retire(tenant, source, needed) == 0
        await _cover(tenant, source, scenario, needed)
        # A running worker can still have a checkpoint containing the raw ID.
        assert await _retire(tenant, source, needed) == (0 if running else 1)


async def test_scope_and_reversal_do_not_drop_legacy_protection(workspace, drill, vk_sources, caplog):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope(1):
        await _publish(workspace.tenants[1].id, vk_sources[1], scheduled=True)
    with workspace.scope():
        original = await Source.objects.get(id=source)
        sibling = await Source.objects.create(
            tenant_id=tenant,
            platform_id=original.platform_id,
            name="Sibling",
            external_id="102",
            source_type=original.source_type,
            is_active=True,
            params={},
        )
        await _publish(tenant, sibling.id, scheduled=True)
        digest = await _stage(tenant, source, "Other scope")
        async with without_schedules(seal=True):
            assert await _retire(tenant, source, digest) == 0
            assert await _left(source) == {digest}
        caplog.clear()
        async with without_schedules(seal=True, sources=True):
            assert await _retire(tenant, source, digest) == 1
        scenario = await AgentScenario.objects.create(tenant_id=tenant, name="Old", base_prompt="Legacy")
        await create_legacy_schedule(
            tenant_id=tenant,
            name="Old",
            job_type="analyze",
            cron_expr="@once",
            agent_scenario_id=scenario.id,
            is_active=True,
        )
        staged = await _stage(tenant, source, "Legacy")
        assert await _retire(tenant, source, staged) == 0
        assert await _left(source) == {staged}
        assert "task_staged_retirement_failed" not in caplog.text


@pytest.mark.parametrize("days", [("2026-06-01", "2026-06-30"), ("2026-06-30", "2026-06-01")])
async def test_paused_schedule_keeps_each_queued_window(workspace, drill, vk_sources, days):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        scenario = await AgentScenario.objects.create(tenant_id=tenant, name="Two windows", base_prompt="Observe")
        task = await create_legacy_schedule(
            tenant_id=tenant,
            name="Paused",
            job_type="analyze",
            cron_expr="@once",
            agent_scenario_id=scenario.id,
            is_active=False,
        )
        first, last = [await _stage(tenant, source, day, day) for day in days]
        gap = await _stage(tenant, source, "Between windows", "2026-06-15")
        for day, status in zip(days, ("running", "pending")):
            await create_legacy_job(
                tenant_id=tenant,
                agent_task_id=task.id,
                job_type="analyze",
                status=status,
                run_at=datetime.now(timezone.utc),
                payload={"cli_dates": {"start_date": day, "end_date": day}},
            )
        assert await _retire(tenant, source, first, gap, last) == 1
        assert await _left(source) == {first, last}

        fingerprint = analysis_fingerprint(
            scenario,
            trigger_config=task.trigger_config,
            task_payload=task.payload,
            output_schema=compile_scenario_output(scenario).schema,
        )
        async with async_session_maker() as db, db.begin():
            db.add(
                AnalyzedContentReceipt(
                    tenant_id=tenant,
                    source_id=source,
                    content_hash=first,
                    analysis_fingerprint=fingerprint,
                )
            )
        assert await _retire(tenant, source, first, last) == 1
        assert await _left(source) == {last}


@pytest.mark.parametrize("consumer", ["queued", "linked", "default", "explicit"])
async def test_retirement_observes_callers_uncommitted_consumer(workspace, drill, vk_sources, consumer):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        old = await AgentScenario.objects.create(tenant_id=tenant, name="Previous", base_prompt="Old", is_default=True)
        pin = await AgentScenario.objects.create(
            tenant_id=tenant,
            name="Pending",
            base_prompt="New",
            is_active=consumer not in ("default", "explicit"),
        )
        active_hash = await _stage(tenant, source, "In window")
        outside = await _stage(tenant, source, "Out of window", "2026-06-29")
        payload = {"source_ids": [source], "cli_dates": {"start_date": "2026-06-30"}}
        if consumer != "queued":
            if consumer == "explicit":
                payload["scenario_id"] = pin.id
            await JobManager().enqueue("analyze", payload, tenant_id=tenant)
        current = analysis_fingerprint(old, output_schema=compile_scenario_output(old).schema)
        async with async_session_maker() as db:
            if consumer in ("queued", "linked"):
                task = await create_legacy_schedule(
                    session=db,
                    tenant_id=tenant,
                    name="Paused",
                    job_type="analyze",
                    cron_expr="@once",
                    agent_scenario_id=pin.id,
                    is_active=False,
                )
                await seed_source_links(db, task.id, [source])
                if consumer == "queued":
                    await create_legacy_job(
                        session=db,
                        tenant_id=tenant,
                        agent_task_id=task.id,
                        job_type="analyze",
                        run_at=datetime.now(timezone.utc),
                        payload=payload,
                    )
            else:
                if consumer == "default":
                    (await db.get(AgentScenario, old.id)).is_default = False
                    (await db.get(AgentScenario, pin.id)).is_default = True
                (await db.get(AgentScenario, pin.id)).is_active = True
                await db.flush()
            deleted = await CollectedItem.objects.delete_hashes(
                db,
                source,
                [active_hash, outside],
                tenant_id=tenant,
                analysis_fingerprint=current,
            )
            assert deleted == 1
            assert set(await db.scalars(select(CollectedItem.content_hash).filter_by(source_id=source))) == {
                active_hash
            }
            await db.rollback()
        assert await _left(source) == {active_hash, outside}
        # The taskless jobs were committed before the transaction. A
        # different analysis still sees their original window after rollback.
        if consumer != "queued":
            async with async_session_maker() as db:
                assert (
                    await CollectedItem.objects.delete_hashes(
                        db,
                        source,
                        [active_hash, outside],
                        tenant_id=tenant,
                        analysis_fingerprint=CURRENT,
                    )
                    == 1
                )
                assert set(await db.scalars(select(CollectedItem.content_hash).filter_by(source_id=source))) == {
                    active_hash
                }
                await db.rollback()
        # Keep the same fingerprint as the initial call to isolate rollback.
        async with async_session_maker() as db, db.begin():
            assert (
                await CollectedItem.objects.delete_hashes(
                    db,
                    source,
                    [active_hash, outside],
                    tenant_id=tenant,
                    analysis_fingerprint=current,
                )
                == 2
            )
        assert await _left(source) == set()


async def test_analysis_without_run_dates_ignores_stale_source_window(workspace, drill, vk_sources):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        await AgentScenario.objects.create(tenant_id=tenant, name="Default", base_prompt="Current", is_default=True)
        async with async_session_maker() as db, db.begin():
            (await db.get(Source, source)).params = {"cli_dates": {"start_date": "2026-07-01"}}
        await JobManager().enqueue("analyze", {"source_ids": [source]}, tenant_id=tenant)
        digest = await _stage(tenant, source, "The worker drains all staged dates")
        async with async_session_maker() as db, db.begin():
            assert (
                await CollectedItem.objects.delete_hashes(
                    db,
                    source,
                    [digest],
                    tenant_id=tenant,
                    analysis_fingerprint=CURRENT,
                )
                == 0
            )
        assert await _left(source) == {digest}


async def test_retirement_queue_limit_precedes_source_filter(workspace, drill, vk_sources):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        digest = await _stage(tenant, source, "Bounded queue")
        async with async_session_maker() as db, db.begin():
            for _ in range(200):
                db.add(
                    Job(
                        tenant_id=tenant,
                        job_type="analyze",
                        payload={"source_ids": [vk_sources[1]]},
                        run_at=datetime.now(timezone.utc),
                    )
                )
        async with async_session_maker() as db:
            assert (
                await CollectedItem.objects.delete_hashes(
                    db,
                    source,
                    [digest],
                    tenant_id=tenant,
                    analysis_fingerprint=CURRENT,
                )
                == 1
            )
            await db.rollback()
        await JobManager().enqueue("analyze", {"source_ids": [vk_sources[1]]}, tenant_id=tenant)
        async with async_session_maker() as db, db.begin():
            assert (
                await CollectedItem.objects.delete_hashes(
                    db,
                    source,
                    [digest],
                    tenant_id=tenant,
                    analysis_fingerprint=CURRENT,
                )
                == 0
            )
        assert await _left(source) == {digest}


async def test_sibling_comment_matches_even_when_only_parent_is_retiring(workspace, drill, phrase_sources, caplog):
    tenant, source = workspace.tenants[0].id, phrase_sources[0]
    with workspace.scope():
        await _publish(tenant, source, scheduled=True, queries=["orchid"])
        parent = await _stage(tenant, source, "Parent")
        comment = await _stage(tenant, source, "Orchid reply")
        async with async_session_maker() as db, db.begin():
            row = await db.scalar(select(CollectedItem).filter_by(source_id=source, content_hash=comment))
            row.content_type = "comment"
            row.parent_external_id = "Parent"
        async with without_schedules(seal=True, sources=True):
            assert await _retire(tenant, source, parent) == 0
            assert await _left(source) == {parent, comment}
            assert "task_staged_retirement_failed" not in caplog.text


async def test_unknown_then_unreadable_run_never_proves_safe_deletion(workspace, drill, vk_sources, caplog):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        task, ref, scenario = await _publish(tenant, source)
        admitted = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="held")
        digest = await _stage(tenant, source, "Unresolved")
        await _cover(tenant, source, scenario, digest)
        async with async_session_maker() as db, db.begin():
            run = await db.get(TaskRun, admitted.run_id)
            run.status = "unknown"
        async with without_schedules(seal=True, sources=True):
            assert await _retire(tenant, source, digest) == 0
            assert "task_staged_retirement_failed" not in caplog.text
            async with async_session_maker() as db, db.begin():
                (await db.get(TaskRun, admitted.run_id)).admitted_inputs_encrypted = "unreadable"
            assert await _retire(tenant, source, digest) == 0
            assert "task_staged_retirement_failed" in caplog.text
            assert "unreadable" not in caplog.text
            assert await _left(source) == {digest}


@pytest.mark.parametrize("lost", [False, True])
async def test_only_the_current_claim_can_release_its_started_step(workspace, drill, vk_sources, lost, caplog):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        task, ref, scenario = await _publish(tenant, source)
        admitted = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="owned")
        claim = JobClaim.capture(await JobManager.claim_job(admitted.job_id))
        digest = await _stage(tenant, source, "Started")
        await _cover(tenant, source, scenario, digest)
        async with async_session_maker() as db, db.begin():
            run = await db.get(TaskRun, admitted.run_id)
            run.result = {"steps": {"read": {"status": "done"}, "analyze": {"status": "started"}}}
            if lost:
                (await db.get(Job, admitted.job_id)).started_at += timedelta(seconds=1)
        async with without_schedules(seal=True, sources=True):
            token = progress.bind(progress.ProgressSession(claim))
            try:
                assert await _retire(tenant, source, digest) == (0 if lost else 1)
                assert await _left(source) == ({digest} if lost else set())
                if not lost:
                    assert "task_staged_retirement_failed" not in caplog.text
            finally:
                progress.unbind(token)


async def test_post_without_external_id_still_matches_text(workspace, drill, phrase_sources):
    tenant, source = workspace.tenants[0].id, phrase_sources[0]
    with workspace.scope():
        await _publish(tenant, source, scheduled=True, queries=["orchid"])
        row = CollectedItem(tenant_id=tenant, source_id=source, platform="vk", text="Orchid")
        row.content_hash = item_hash(row.as_agent_item())
        async with async_session_maker() as db, db.begin():
            db.add(row)
        async with without_schedules(seal=True, sources=True):
            assert await _retire(tenant, source, row.content_hash) == 0
            assert await _left(source) == {row.content_hash}


async def test_read_holds_staged_ids_until_worker_checkpoint_commit(workspace, drill, vk_sources):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        digest = await _stage(tenant, source, "Reading")
        context = SimpleNamespace(
            tenant_id=tenant,
            effective_at=datetime.now(timezone.utc),
            plan=SimpleNamespace(social_plan=None, effect_preview=None, effect_rehearsal=None),
        )
        step = SimpleNamespace(operation="social.cached", window=None, parameters=None, max_items=1)
        resource = SimpleNamespace(selection=ResourceSelection(ResourceKind.SOCIAL_SOURCE, source))
        async with without_schedules(seal=True, sources=True):
            async with async_session_maker() as reader, reader.begin():
                selected = await _read_sources(reader, context, step, {}, [resource])
                assert selected.count == 1 and selected.output[0][0] == source
                async with async_session_maker() as other:
                    with pytest.raises(DBAPIError) as failure:
                        await other.scalar(
                            select(CollectedItem.id).filter_by(id=selected.output[0][1]).with_for_update(nowait=True)
                        )
                assert failure.value.orig.sqlstate == "55P03"
            assert await _retire(tenant, source, digest) == 1


@pytest.mark.parametrize(
    "zone,start,hours",
    [
        ("Europe/Kirov", "2026-12-22T21:00:00+00:00", 24),
        ("Europe/Berlin", "2026-03-28T23:00:00+00:00", 23),
        ("Europe/Berlin", "2026-10-24T22:00:00+00:00", 25),
        ("America/New_York", "2026-12-23T05:00:00+00:00", 24),
        ("UTC", "2026-12-23T00:00:00+00:00", 24),
    ],
)
async def test_scheduled_read_and_retirement_share_local_midnights(workspace, drill, vk_sources, zone, start, hours):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    first = datetime.fromisoformat(start)
    following = first + timedelta(hours=hours)
    instant = first + timedelta(hours=1)
    tick = timedelta(microseconds=1)
    pin = {"mode": "api"}
    binding = Binding(name="vk", capability="vk.posts.read", resource_id=source, vk_access=pin)
    with workspace.scope():
        scenario = await AgentScenario.objects.create(tenant_id=tenant, name="Daily", base_prompt="Synthetic")
        task = await task_service.create(CreateTask(title="Local day"))
        plan = map_social_plan(
            {
                "task_plan": {
                    "source_scope": "selected",
                    "source_ids": [source],
                    "scenario_id": scenario.id,
                    "vk_access": pin,
                    "trigger": {"type": "schedule", "cron": "0 1 * * *", "timezone": zone},
                }
            },
            job_type="analyze",
            bindings=(binding,),
        )
        with pytest.raises(TaskRunAdmissionError, match="payer_unavailable"):
            validate_admissible_plan(plan)
        # Explicit synthetic consent for the scheduled consumer. No model step runs.
        plan = plan.model_copy(update={"pay_with_own_account": True})
        ref = await execution_plan_service.publish(task.id, task.version, plan.model_dump_json())
        armed = await task_trigger_service.configure(
            task.id, revision=ref.revision, expected_version=ref.task_version, enabled=True
        )
        async with async_session_maker() as db, db.begin():
            (await db.get(TaskTrigger, armed.trigger_id)).next_due_at = instant
        hashes = [
            await _stage(tenant, source, f"edge-{index}", at.isoformat())
            for index, at in enumerate((first - tick, first, following - tick, following))
        ]
        expected = set(hashes[1:3])
        context = SimpleNamespace(tenant_id=tenant, effective_at=instant, plan=plan)
        resource = SimpleNamespace(selection=binding.selection())
        async with without_schedules(seal=True, sources=True):
            async with async_session_maker() as db:
                output = await _read_sources(db, context, plan.steps[0], {}, [resource])
                ids = [row_id for _, row_id in output.output]
                selected = set(await db.scalars(select(CollectedItem.content_hash).where(CollectedItem.id.in_(ids))))
            assert await _retire(tenant, source, *hashes) == 2
            assert selected == await _left(source) == expected


async def test_staged_retirement_survives_physical_contraction_and_rollback(workspace, drill, phrase_sources):
    from sqlalchemy import text

    from app.services.collection.source_deletion import SourceDeleteScopeError, verified_source_contraction
    from tests.shared.maintenance_storage import contract_schedules

    tenant, source = workspace.tenants[0].id, phrase_sources[0]
    with workspace.scope():
        _, _, scenario = await _publish(tenant, source, scheduled=True, window=FIXED, queries=["orchid"])
        needed = await _stage(tenant, source, "White orchid")
        covered = await _stage(tenant, source, "Red orchid")
        spent = await _stage(tenant, source, "Rose")
        async with async_session_maker() as db:

            async def retire():
                # A second session would wait on the sources lock held by this savepoint.
                async with asyncio.timeout(5):
                    return await CollectedItem.objects.delete_hashes(
                        db, source, [needed, spent, covered], tenant_id=tenant, analysis_fingerprint=CURRENT
                    )

            async def remaining():
                return set(await db.scalars(select(CollectedItem.content_hash).filter_by(source_id=source)))

            point = await db.begin_nested()
            await db.execute(
                text("ALTER TABLE t12_drill.agent_task_sources ADD CONSTRAINT t101_no_links CHECK (false)")
            )
            async with verified_source_contraction(db):
                await contract_schedules(db)
                # Only the caller can see this scenario receipt before rollback.
                db.add(
                    AnalyzedContentReceipt(
                        tenant_id=tenant,
                        source_id=source,
                        content_hash=covered,
                        analysis_fingerprint="b" * 64,
                        scenario_id=scenario.id,
                        analytics_id=None,
                    )
                )
                queued = Job(tenant_id=tenant, job_type="analyze", run_at=datetime.now(timezone.utc))
                db.add(queued)
                await db.flush()
                assert await retire() == 0
                assert await remaining() == {needed, spent, covered}
                await db.delete(queued)
                await db.flush()
                assert await retire() == 2
                assert await remaining() == {needed}
            with pytest.raises(SourceDeleteScopeError):
                await retire()
            await point.rollback()
            assert await remaining() == {needed, spent, covered}
        assert await _retire(tenant, source, needed, spent, covered) == 1
        assert await _left(source) == {needed, covered}


async def test_private_staged_lane_only_matches_its_linked_owner(workspace, drill, vk_sources):
    tenant, shared = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        scenario = await AgentScenario.objects.create(tenant_id=tenant, name="Scoped", base_prompt="Analysis")
        owner = await create_legacy_schedule(
            tenant_id=tenant,
            name="Owner",
            job_type="analyze",
            agent_scenario_id=scenario.id,
            cron_expr="@once",
            is_active=True,
        )
        async with async_session_maker() as db, db.begin():
            existing = await db.get(Source, shared)
            lane = Source(
                tenant_id=tenant,
                platform_id=existing.platform_id,
                name="Private",
                external_id="private",
                source_type=existing.source_type,
                owner_task_id=owner.id,
                owner_user_id=workspace.user.id,
                is_active=True,
                params={},
            )
            db.add(lane)
            await db.flush()
            await db.refresh(lane)
            assert lane.lane_private
            await seed_source_links(db, owner.id, [lane.id])
        private_hash = await _stage(tenant, lane.id, "Owned input")
        shared_hash = await _stage(tenant, shared, "Unselected input")
        assert await _retire(tenant, shared, shared_hash) == 1
        assert await _retire(tenant, lane.id, private_hash) == 0
        assert await _left(lane.id) == {private_hash}
        await JobManager().enqueue("analyze", {"source_ids": [lane.id]}, tenant_id=tenant)
        current = analysis_fingerprint(
            scenario,
            trigger_config=owner.trigger_config,
            task_payload=owner.payload,
            output_schema=compile_scenario_output(scenario).schema,
        )
        async with async_session_maker() as db, db.begin():
            assert (
                await CollectedItem.objects.delete_hashes(
                    db,
                    lane.id,
                    [private_hash],
                    tenant_id=tenant,
                    analysis_fingerprint=current,
                )
                == 1
            )


async def test_broken_inline_analysis_protects_input_until_default_is_available(workspace, drill, vk_sources):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        inactive = await AgentScenario.objects.create(
            tenant_id=tenant,
            name="Inactive",
            base_prompt="Historical",
            is_active=False,
        )
        task = await create_legacy_schedule(
            tenant_id=tenant,
            name="Inline",
            job_type="collect",
            agent_scenario_id=inactive.id,
            cron_expr="@once",
            is_active=False,
        )
        await create_legacy_job(
            tenant_id=tenant,
            agent_task_id=task.id,
            job_type="collect",
            run_at=datetime.now(timezone.utc),
            payload={"analyze_inline": True},
        )
        digest = await _stage(tenant, source, "Still needed")
        async with async_session_maker() as db, db.begin():
            assert (
                await CollectedItem.objects.delete_hashes(
                    db,
                    source,
                    [digest],
                    tenant_id=tenant,
                    analysis_fingerprint=CURRENT,
                )
                == 0
            )
        default = await AgentScenario.objects.create(
            tenant_id=tenant, name="Fallback", base_prompt="New", is_default=True
        )
        current = analysis_fingerprint(
            default,
            trigger_config=task.trigger_config,
            task_payload=task.payload,
            output_schema=compile_scenario_output(default).schema,
        )
        async with async_session_maker() as db, db.begin():
            assert (
                await CollectedItem.objects.delete_hashes(
                    db,
                    source,
                    [digest],
                    tenant_id=tenant,
                    analysis_fingerprint=current,
                )
                == 1
            )
