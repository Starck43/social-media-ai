"""Synthetic inventory and dry-run handback only: full task ledgers under a disposable, transaction-held fence.

This is not a drain protocol or a reader callable by an operator. In particular,
row/table locks cannot stop an external effect already in flight.
"""

import json
import os
from datetime import timedelta, timezone
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import BotAction, Job
from app.models.planner import Task, TaskEffectReceipt, TaskRun, TaskTrigger
from app.services import task_run_effect_claim
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.legacy_migration import _agent_fingerprint
from app.services.social.guards import GuardsChecker
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_run_effect_claim import DRILL_SCHEMA, synthetic_effect_sink
from app.types import BotActionStatus
from scripts.p22_t99_reversal_window import (
    Cohort,
    DrainObservation,
    GuardPolicy,
    LegacyEffect,
    NativeEffect,
    WindowCheck,
    check_windows,
)
from tests.jobs.test_p22_t99_effect_claim_db import _admit, _execute
from tests.shared.legacy_schedules import AgentTask
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t99_effect_claim_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

# Only literals in the dedicated schema, never caller-selected identifiers.
LOCK_FIXTURE = text(
    "LOCK TABLE t99_effect_drill.agent_tasks, t99_effect_drill.task_plan_revisions, "
    "t99_effect_drill.tasks, t99_effect_drill.task_triggers, t99_effect_drill.jobs, t99_effect_drill.task_runs, "
    "t99_effect_drill.bot_actions, t99_effect_drill.task_effect_receipts IN SHARE ROW EXCLUSIVE MODE NOWAIT"
)
WRITER_LOCKS = (
    text("LOCK TABLE t99_effect_drill.bot_actions IN ROW EXCLUSIVE MODE NOWAIT"),
    text("LOCK TABLE t99_effect_drill.task_effect_receipts IN ROW EXCLUSIVE MODE NOWAIT"),
)


@pytest.fixture(scope="session", autouse=True)
async def private_inventory_target():
    if os.getenv("P22_T99_INVENTORY_DRILL") != "1":
        pytest.skip("Requires the dedicated disposable R3 schema")
    assert require_isolated_schema() == DRILL_SCHEMA
    assert not settings.NATIVE_EFFECT_REHEARSAL_ENABLED
    async with async_session_maker() as session:
        assert await session.scalar(
            text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''")
        )
        assert (await session.scalars(text("SELECT version_num FROM t99_effect_drill.alembic_version"))).all() == [
            "0187"
        ]


def _utc(db_time):
    if db_time is None:
        return None
    assert db_time.tzinfo is not None and db_time.utcoffset() is not None
    return db_time.astimezone(timezone.utc)


async def _native_plan(workspace, source, task=None):
    raw = {
        "dry_run": False,
        "bindings": [
            {"name": "cached", "capability": "vk.posts.read", "resource_id": source, "vk_access": {"mode": "api"}}
        ],
        "steps": [{"name": "one", "operation": "social.cached", "bindings": ["cached"], "max_items": 5}],
        "effect_rehearsal": {"keywords": ["synthetic"], "rate_limit_per_hour": 1, "cooldown_seconds": 0},
    }
    with workspace.scope():
        if task is None:
            task = await task_service.create(CreateTask(title="Isolated inventory control"))
            version = task.version
        else:
            version = (await execution_plan_service.get_reference(task.id)).task_version
        ref = await execution_plan_service.publish(task.id, version, json.dumps(raw), require_runnable=True)
    return ref


async def _fixture_pair(workspace, ref, legacy_status=None):
    # This is an explicit synthetic pairing, NOT an inferred legacy-to-native map.
    tenant = workspace.tenants[0].id
    async with async_session_maker() as s, s.begin():
        old = AgentTask(
            tenant_id=tenant,
            name="Isolated R3 definition",
            cron_expr="0 9 * * *",
            job_type="analyze",
            is_active=False,
            dry_run=True,
            rate_limit_per_hour=1,
            cooldown_seconds=0,
        )
        s.add(old)
        await s.flush()
        await s.refresh(old)
        if legacy_status is not None:
            s.add(
                BotAction(tenant_id=tenant, agent_task_id=old.id, status=legacy_status, executed_at=None, dry_run=True)
            )
        return Cohort(tenant, old.id, ref.task_id, ref.revision, _agent_fingerprint(old), GuardPolicy(1, 0))


def _lock_conflict(error):
    return getattr(error.orig, "sqlstate", None) == "55P03" or getattr(error.orig, "pgcode", None) == "55P03"


async def _challenge_writers(reader_pid, *, held):
    # Exercise PostgreSQL's actual writer lock on both ledgers without modifying either.
    for writer_lock in WRITER_LOCKS:
        async with async_session_maker() as other, other.begin():
            assert await other.scalar(select(func.pg_backend_pid())) != reader_pid
            if held:
                with pytest.raises(DBAPIError) as error:
                    async with other.begin_nested():
                        await other.execute(writer_lock)
                assert _lock_conflict(error.value)
            else:
                await other.execute(writer_lock)


async def _inspect(
    workspace, expected, *, terminal_runs=(), challenge=False, acknowledgement=None, return_version=None
):
    """Only the test harness has writers; no worker, network, or external send is present."""
    tenant, task = expected.tenant_id, expected.task_id
    # NOWAIT refusal cannot be converted into an empty inventory.
    async with async_session_maker() as s, s.begin():
        try:
            async with s.begin_nested():
                await s.execute(LOCK_FIXTURE)
        except DBAPIError as error:
            if not _lock_conflict(error):
                raise
            return WindowCheck("hold", "fixture_fence_busy"), (), ()
        pid = await s.scalar(select(func.pg_backend_pid()))
        if challenge:
            await _challenge_writers(pid, held=True)
        old = (
            await s.scalars(
                select(AgentTask).where(AgentTask.tenant_id == tenant, AgentTask.id == expected.legacy_task_id)
            )
        ).one()
        with workspace.scope():
            plan = await execution_plan_service.get_plan(task, session=s)
        cfg = plan["plan"]["effect_rehearsal"]
        native_policy = GuardPolicy(cfg["rate_limit_per_hour"], cfg["cooldown_seconds"])
        old_policy = GuardPolicy(old.rate_limit_per_hour, old.cooldown_seconds)
        observed_pair = Cohort(tenant, old.id, plan["task_id"], plan["revision"], _agent_fingerprint(old), old_policy)

        a, n = BotAction, TaskEffectReceipt
        legacy_rows = (
            await s.execute(
                select(a.tenant_id, a.agent_task_id, a.id, a.status, a.created_at, a.executed_at)
                .where(a.tenant_id == tenant, a.agent_task_id == old.id)
                .order_by(a.id)
            )
        ).all()
        native_rows = (
            await s.execute(
                select(
                    n.tenant_id,
                    n.task_id,
                    n.revision,
                    n.id,
                    n.state,
                    n.reserved_at,
                    n.started_at,
                    n.settled_at,
                    n.run_id,
                    n.job_id,
                    n.effect_key,
                )
                .where(n.tenant_id == tenant, n.task_id == task)
                .order_by(n.id)
            )
        ).all()
        legacy = tuple(
            LegacyEffect(t, i, aid, status.name, _utc(c), _utc(e)) for t, i, aid, status, c, e in legacy_rows
        )
        # Only the single callback observed independently by the fixture can attest a row.
        native = tuple(
            NativeEffect(
                t,
                i,
                r,
                rid,
                st,
                _utc(a),
                _utc(b),
                _utc(c),
                acknowledgement == (t, i, r, rid, run, job, key) and (run, "done") in terminal_runs,
            )
            for t, i, r, rid, st, a, b, c, run, job, key in native_rows
        )
        # All synthetic workers were synchronously joined. Compare their independently
        # observed run IDs and terminal outcomes; a generic failed job is not evidence.
        runs = (
            await s.execute(
                select(TaskRun.id, TaskRun.status)
                .where(TaskRun.tenant_id == tenant, TaskRun.task_id == task)
                .order_by(TaskRun.id)
            )
        ).all()
        as_of = _utc(await s.scalar(select(func.clock_timestamp())))
        marker = sha256(uuid4().bytes).hexdigest()  # labels THIS observation; never a proof of a fence
        observed = DrainObservation(
            cohort=observed_pair,
            fence=marker,
            as_of=as_of,
            writers_drained=True,
            inventory_complete=True,
            checkpoint_settled=(not old.is_active and tuple(map(tuple, runs)) == terminal_runs),
            legacy_policy=old_policy,
            native_policy=native_policy,
            legacy=legacy,
            native=native,
        )
        result = check_windows(expected, current_fence=marker, as_of=as_of, observed=observed)
        if return_version is not None and result.outcome == "windows_elapsed":
            # Only this disposable manual pair. Never infer worker exit from a DB lock.
            assert old.dry_run and old.next_run_at is None and not old.is_active
            assert len(native) == len(legacy) == 1 and native[0].exact_receipt_verified
            assert not await s.scalar(select(TaskTrigger.id).filter_by(tenant_id=tenant, task_id=task))
            ((run_id, status),) = runs
            assert status == "done" and run_id == acknowledgement[4]
            run = await s.get(TaskRun, run_id)
            job = await s.get(Job, acknowledgement[5])
            assert run.job_id == job.id and job.task_run_id == run_id and job.tenant_id == tenant
            assert job.status == "done" and job.finished_at and job.agent_task_id is None
            assert run.principal_id == run.manual_actor_id == job.initiated_by_user_id == workspace.user.id
            assert run.payer_user_id is None and run.revision == expected.revision
            assert not await s.scalar(select(Job.id).filter_by(tenant_id=tenant, agent_task_id=old.id))
            with workspace.scope():
                assert (await GuardsChecker(BotAction.objects).check(old))[0] is True
                await task_service.pause(task, return_version, "Synthetic reversal", session=s)
            old.is_active = True
            await s.flush()
        if challenge:
            await _challenge_writers(pid, held=True)
    if challenge:
        # A new reader keeps one backend busy while challengers demonstrate the writer locks have been released.
        async with async_session_maker() as observer:
            await _challenge_writers(await observer.scalar(select(func.pg_backend_pid())), held=False)
    return result, legacy, native


@pytest.mark.parametrize("unresolved", [True, False], ids=["aged-started-r1", "recent-settled-r1"])
async def test_old_revision_is_not_a_cold_current_revision(workspace, vk_sources, simulator, monkeypatch, unresolved):
    async with async_session_maker() as s:
        probe = _utc(await s.scalar(select(func.clock_timestamp())))
    now = probe - timedelta(minutes=125 if unresolved else 5)

    async def clock(_session):
        return now

    monkeypatch.setattr(task_run_effect_claim, "_effect_now", clock)
    if unresolved:
        simulator.side_effect = None
        simulator.return_value = None
    with synthetic_effect_sink(simulator):
        task, r1, first = await _admit(workspace, vk_sources[0])
        assert (await _execute(first))["status"] == ("failed" if unresolved else "done")
        r2 = await _native_plan(workspace, vk_sources[0], task)
        assert r2.revision == r1.revision + 1
        now = probe
        with workspace.scope():
            second = await task_run_service.admit_manual(task.id, expected_revision=r2.revision, request_key="r3-guard")
        assert (await _execute(second))["status"] == "failed"
    assert simulator.await_count == 1
    async with async_session_maker() as s:
        run = await s.get(TaskRun, second.run_id)
        assert run.result["code"] == ("task_step_outcome_requires_review" if unresolved else "effect_rehearsal_rate")
    result, legacy, native = await _inspect(
        workspace,
        await _fixture_pair(workspace, r2),
        terminal_runs=((first.run_id, "failed" if unresolved else "done"), (second.run_id, "failed")),
    )
    assert result == WindowCheck("hold", "native_scope_unverified") and not legacy
    (receipt,) = native
    assert (receipt.task_id, receipt.revision) == (task.id, r1.revision)
    assert receipt.state == ("started" if unresolved else "settled")
    assert receipt.started_at == probe - timedelta(minutes=125 if unresolved else 5)


@pytest.mark.parametrize("legacy_status", [BotActionStatus.UNKNOWN, BotActionStatus.EXECUTED])
async def test_legacy_status_and_missing_clock_are_not_filtered(workspace, vk_sources, simulator, legacy_status):
    with synthetic_effect_sink(simulator):
        ref = await _native_plan(workspace, vk_sources[0])
    simulator.assert_not_called()
    result, legacy, native = await _inspect(workspace, await _fixture_pair(workspace, ref, legacy_status))
    assert not native and len(legacy) == 1
    assert legacy[0].status == legacy_status.name and legacy[0].executed_at is None
    assert result == WindowCheck("hold", "legacy_outcome_unverified")
    simulator.assert_not_called()


async def test_other_task_is_not_counted_and_both_writers_are_fenced(workspace, vk_sources, simulator):
    # Deliberately make a real settled effect for a DIFFERENT task in the SAME workspace.
    with synthetic_effect_sink(simulator):
        other, _, admission = await _admit(workspace, vk_sources[0])
        assert (await _execute(admission))["status"] == "done"
    simulator.assert_awaited_once()
    async with async_session_maker() as s:
        assert (
            await s.scalar(
                select(func.count())
                .select_from(TaskEffectReceipt)
                .where(
                    TaskEffectReceipt.tenant_id == workspace.tenants[0].id,
                    TaskEffectReceipt.task_id == other.id,
                    TaskEffectReceipt.run_id == admission.run_id,
                    TaskEffectReceipt.state == "settled",
                )
            )
            == 1
        )
    with synthetic_effect_sink(simulator):
        clean = await _native_plan(workspace, vk_sources[0])
    simulator.assert_called_once()
    simulator.assert_awaited_once()
    assert clean.task_id != other.id
    expected = await _fixture_pair(workspace, clean)
    for lock in WRITER_LOCKS:
        async with async_session_maker() as busy, busy.begin():
            await busy.execute(lock)
            result, legacy, native = await _inspect(workspace, expected)
            assert result == WindowCheck("hold", "fixture_fence_busy") and not legacy and not native
    result, legacy, native = await _inspect(workspace, expected, challenge=True)
    assert not legacy and not native and result == WindowCheck("windows_elapsed")


@pytest.mark.parametrize("age", [5, 65], ids=["legacy-would-admit-too-soon", "both-windows-clear"])
async def test_joined_acknowledgement_under_fence(workspace, vk_sources, simulator, monkeypatch, age):
    async with async_session_maker() as s:
        started = _utc(await s.scalar(select(func.clock_timestamp()))) - timedelta(minutes=age)

    async def clock(_session):
        return started

    observed = []

    async def acknowledge(key):
        async with async_session_maker() as s:
            row = (
                await s.scalars(
                    select(TaskEffectReceipt).where(
                        TaskEffectReceipt.tenant_id == expected.tenant_id, TaskEffectReceipt.task_id == task.id
                    )
                )
            ).one()
            assert row.state == "started" and row.effect_key == key
            assert (row.run_id, row.job_id, row.revision) == (admission.run_id, admission.job_id, ref.revision)
            observed.append(
                (expected.tenant_id, task.id, ref.revision, row.id, admission.run_id, admission.job_id, key)
            )
        return key

    monkeypatch.setattr(task_run_effect_claim, "_effect_now", clock)
    simulator.side_effect = acknowledge
    with synthetic_effect_sink(simulator):
        task, ref, admission = await _admit(workspace, vk_sources[0])
        expected = await _fixture_pair(workspace, ref)
        assert (await _execute(admission))["status"] == "done"

    (ack,) = observed
    terminal = ((admission.run_id, "done"),)
    async with async_session_maker() as s:
        old = await s.get(AgentTask, expected.legacy_task_id)
        with workspace.scope():
            assert (await GuardsChecker(BotAction.objects).check(old))[0] is True

    for wrong in (None, (*ack[:-1], "wrong"), (*ack[:-2], admission.job_id + 1, ack[-1])):
        refused, _, _ = await _inspect(workspace, expected, terminal_runs=terminal, acknowledgement=wrong)
        assert refused == WindowCheck("hold", "native_outcome_unverified")

    result, legacy, native = await _inspect(
        workspace, expected, terminal_runs=terminal, acknowledgement=ack, challenge=True
    )
    assert not legacy and len(native) == 1 and native[0].exact_receipt_verified
    assert result == WindowCheck("wait" if age == 5 else "windows_elapsed", None, started + timedelta(hours=1))
    simulator.assert_awaited_once_with(ack[-1])


@pytest.mark.parametrize("native_age,legacy_age", [(5, 130), (65, 5), (65, 130)])
async def test_dry_handback_preserves_both_ledgers(
    workspace, vk_sources, simulator, monkeypatch, native_age, legacy_age
):
    async with async_session_maker() as s:
        now = _utc(await s.scalar(select(func.clock_timestamp())))

    async def clock(_session):
        return now - timedelta(minutes=native_age)

    monkeypatch.setattr(task_run_effect_claim, "_effect_now", clock)
    with synthetic_effect_sink(simulator):
        task, ref, admission = await _admit(workspace, vk_sources[0])
        expected = await _fixture_pair(workspace, ref)
        assert (await _execute(admission))["status"] == "done"
    simulator.assert_awaited_once()
    (key,) = simulator.await_args.args
    async with async_session_maker() as s, s.begin():
        effect = (
            await s.scalars(
                select(TaskEffectReceipt).filter_by(
                    tenant_id=expected.tenant_id, task_id=task.id, run_id=admission.run_id, job_id=admission.job_id
                )
            )
        ).one()
        assert effect.effect_key == key and effect.state == "settled"
        version = (await s.get(Task, task.id)).version
        at = now - timedelta(minutes=legacy_age)
        prior = BotAction(
            tenant_id=expected.tenant_id,
            agent_task_id=expected.legacy_task_id,
            status=BotActionStatus.EXECUTED,
            dry_run=True,
            created_at=at,
            executed_at=at,
        )
        s.add(prior)
        await s.flush()

    ack = (expected.tenant_id, task.id, ref.revision, effect.id, admission.run_id, admission.job_id, key)

    async def handback():
        return await _inspect(
            workspace,
            expected,
            terminal_runs=((admission.run_id, "done"),),
            challenge=True,
            acknowledgement=ack,
            return_version=version,
        )

    clear = min(native_age, legacy_age) > 60
    if clear:
        # Lose the transaction after the pause and verify a fresh attempt is safe.
        with monkeypatch.context() as scoped:
            original = task_service.pause

            async def pause_then_abort(*args, **kwargs):
                await original(*args, **kwargs)
                raise RuntimeError("fixture rollback")

            scoped.setattr(task_service, "pause", pause_then_abort)
            with pytest.raises(RuntimeError, match="fixture rollback"):
                await handback()
        async with async_session_maker() as s:
            assert (await s.get(Task, task.id)).paused_at is None
            assert not (await s.get(AgentTask, expected.legacy_task_id)).is_active

    result, legacy, native = await handback()
    assert result.outcome == ("windows_elapsed" if clear else "wait")
    assert [r.action_id for r in legacy] == [prior.id] and [r.receipt_id for r in native] == [effect.id]
    async with async_session_maker() as s:
        old = await s.get(AgentTask, expected.legacy_task_id)
        assert old.is_active is clear and old.dry_run
        assert ((await s.get(Task, task.id)).paused_at is not None) is clear
        assert (await s.get(BotAction, prior.id)).agent_task_id == old.id
        assert (await s.get(TaskEffectReceipt, effect.id)).effect_key == key
    if clear:
        with workspace.scope(), synthetic_effect_sink(simulator):
            replay = await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key="effect-1"
            )
            assert replay.replayed and replay.run_id == admission.run_id
            late = await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key="after-return"
            )
            assert (await _execute(late))["status"] == "failed"
            assert (await GuardsChecker(BotAction.objects).check(old))[0] is True
            async with async_session_maker() as s, s.begin():
                assert (await s.get(TaskRun, late.run_id)).result["code"] == "plan_revision_unavailable"
                s.add(
                    BotAction(
                        tenant_id=old.tenant_id,
                        agent_task_id=old.id,
                        status=BotActionStatus.EXECUTED,
                        dry_run=True,
                        executed_at=now,
                    )
                )
            assert await BotAction.objects.count_actions_in_window(agent_task_id=old.id) == 1
            assert (await GuardsChecker(BotAction.objects).check(old))[0] is False
    simulator.assert_awaited_once_with(key)
