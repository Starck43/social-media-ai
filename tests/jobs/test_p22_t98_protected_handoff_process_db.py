"""Real one-slot contender and restart witness; private PG and fixture transport only."""

import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from traceback import extract_tb
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from app.channels import registry
from app.core.config import settings
from app.core.database import async_engine, async_session_maker
from app.core.pii import decrypt_pii
from app.core.tenant_context import tenant_scope
from app.integrations.task_resources import ResolutionIssue
from app.models import AIAnalytics, DigestRun, DigestSubscription, DigestSubscriptionBatch, Job
from app.models.notifications.digest_subscription import DigestSubscriptionOccurrence
from app.models.planner import TaskRun
from app.services import task_run_results
from app.services.digest import builder, protected_handoff, subscriptions
from app.services.execution_plan_contracts import parse_execution_plan
from app.services.planner.tasks import PlannerUnavailable
from tests.jobs.test_p22_t55_digest_subscriptions_db import delivery as delivery
from tests.jobs.test_p22_t55_digest_subscriptions_db import expire_owned_admission_audit as expire_owned_admission_audit
from tests.jobs.test_p22_t98_digest_custody_db import ZONE, _execute, _native_history
from tests.jobs.test_p22_t98_protected_handoff_db import _stage
from tests.jobs.test_p22_t98_protected_handoff_db import protected as protected
from tests.shared.legacy_admission import LegacyAdmission
from tests.shared.legacy_enqueue import tick_tenant
from tests.shared.legacy_schedules import AgentTask

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
SCHEMA = "t98_protected_drill"
SECRET = "t98-process-witness-synthetic-v1"
# Exact inert data from the vk_sources fixture; never copy a process's ambient VK settings.
VK_FIXTURE_KEY = "synthetic-service-key"
VK_FIXTURE_METHODS = ("wall.get", "groups.getById", "users.get")
VK_FIXTURE_SCOPES = {method: [] for method in VK_FIXTURE_METHODS}
PREFIX = "T98_PROCESS_WITNESS "
TIMEOUT = 35
STDERR_LIMIT = 6144
RELEASE = b"admit\n"
ROOT = Path(__file__).resolve().parents[2]


def _private_settings():
    url = make_url(settings.POSTGRES_URL)
    socket_dir = url.query.get("host")
    assert settings.DB_SCHEMA == SCHEMA and settings.SECRET_KEY == SECRET
    assert url.drivername == "postgresql+asyncpg" and url.host is None and url.port is None
    assert isinstance(socket_dir, str) and Path(socket_dir).is_absolute()


async def _check_socket():
    _private_settings()
    async with async_session_maker() as db:
        assert await db.scalar(text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''"))


def _report(**values):
    print(PREFIX + json.dumps({"pid": os.getpid(), **values}), flush=True)


class AdmissionTrace:
    """Observe only typed exceptions in known runtime frames; never change a lock."""

    def __init__(self):
        self._prelock = protected_handoff.prelock_owner.__code__
        self._tick = protected_handoff.tick_subscription.__code__
        self._workspace_error = None
        self.workspace_acquired = False
        self.transient_workspace_busy = False
        self.hold = None
        self.sqlstate = None

    def __call__(self, frame, event, arg):
        code = frame.f_code
        if code not in (self._prelock, self._tick):
            return None
        if code is self._prelock and event == "line" and frame.f_locals.get("workspace") is not None:
            self.workspace_acquired = True
        if event == "exception":
            _, exc, _ = arg
            if isinstance(exc, DBAPIError) and getattr(exc.orig, "sqlstate", None) == "55P03":
                # The User lock completed, but the Tenant FOR UPDATE NOWAIT did not.
                if code is self._prelock and "user" in frame.f_locals and "workspace" not in frame.f_locals:
                    self._workspace_error = exc
                elif code is self._tick:
                    self.transient_workspace_busy = exc is self._workspace_error
                    self.hold = "workspace_nowait" if self.transient_workspace_busy else "other_nowait"
                    self.sqlstate = "55P03"
            elif code is self._tick and isinstance(exc, (PermissionError, PlannerUnavailable)):
                self.hold = "guard_rejected"
        return self


def _require_synthetic_vk():
    if (
        settings.VK_SERVICE_KEY != VK_FIXTURE_KEY
        or tuple(settings.VK_SERVICE_METHOD_GRANTS or ()) != VK_FIXTURE_METHODS
        or settings.VK_SERVICE_METHOD_SCOPES != VK_FIXTURE_SCOPES
        or settings.VK_SERVICE_GRANTED_SCOPES
    ):
        raise RuntimeError("expected inert fixture-only VK capability configuration")


def _expected_worker_input(evidence):
    return (
        evidence["clock_matches"]
        and evidence["runs"] == evidence["bound_sources"] == evidence["visible_analyses"] == 1
        and evidence["expected_source"]
        and evidence["expected_analysis"]
        and evidence["resolver"] == "resolved"
    )


async def _visible_worker_input(tenant, job_id, due, expected_analysis_id):
    """Read the real worker eligibility without committing any effect."""
    evidence = dict(
        clock_matches=False,
        runs=0,
        bound_sources=0,
        visible_analyses=0,
        expected_source=False,
        expected_analysis=False,
        resolver="not_checked",
    )
    async with async_session_maker() as db, db.begin():
        receipt = await db.scalar(select(DigestSubscriptionOccurrence).filter_by(tenant_id=tenant, job_id=job_id))
        job = await db.scalar(select(Job).filter_by(tenant_id=tenant, id=job_id))
        if receipt is None or job is None or receipt.due_at != due or job.run_at != due:
            return evidence
        evidence["clock_matches"] = True
        sub = await db.scalar(select(DigestSubscription).filter_by(tenant_id=tenant, id=receipt.subscription_id))
        expected = await db.scalar(select(AIAnalytics).filter_by(tenant_id=tenant, id=expected_analysis_id))
        if sub is None or expected is None:
            return evidence
        async with subscriptions._principal(db, sub) as identity:
            runs = list(
                await db.scalars(
                    select(TaskRun)
                    .where(
                        TaskRun.tenant_id == tenant,
                        TaskRun.task_id == sub.task_id,
                        TaskRun.created_at <= due,
                        TaskRun.admitted_inputs_encrypted != "",
                    )
                    .limit(2)
                )
            )
            evidence["runs"] = len(runs)
            if len(runs) != 1:
                return evidence
            snapshot = json.loads(decrypt_pii(runs[0].admitted_inputs_encrypted))
            plan = parse_execution_plan(json.dumps(snapshot["plan"]))
            bindings = [binding for binding in plan.bindings if binding.capability == "vk.posts.read"]
            evidence["bound_sources"] = len(bindings)
            if len(bindings) != 1:
                return evidence
            binding = bindings[0]
            selection = binding.selection()
            evidence["expected_source"] = (
                binding.resource_id == expected.source_id
                and selection.vk_access is not None
                and selection.vk_access.mode == "api"
            )
            if not evidence["expected_source"]:
                return evidence
            resolved = await task_run_results._resolve(db, identity, binding.capability, selection)
            evidence["resolver"] = resolved.value if isinstance(resolved, ResolutionIssue) else "resolved"
            rows = await subscriptions._analyses(db, sub, identity, due)
            evidence["visible_analyses"] = len(rows)
            evidence["expected_analysis"] = [row.id for row in rows] == [expected_analysis_id]
    return evidence


async def _committed_worker_batch(tenant, job_id, due, expected_analysis_id):
    async with async_session_maker() as db:
        receipt = await db.scalar(
            select(DigestSubscriptionOccurrence).filter_by(tenant_id=tenant, job_id=job_id, due_at=due)
        )
        if receipt is None or receipt.batch_id is None:
            return {"status": "missing", "analyses": 0, "expected_analysis": False}
        batch = await db.scalar(
            select(DigestSubscriptionBatch).filter_by(
                tenant_id=tenant, subscription_id=receipt.subscription_id, id=receipt.batch_id
            )
        )
        if batch is None:
            return {"status": "missing", "analyses": 0, "expected_analysis": False}
        return {
            "status": batch.status if batch.status in {"sent", "skipped", "failed"} else "unexpected",
            "analyses": len(batch.analysis_ids),
            "expected_analysis": batch.analysis_ids == [expected_analysis_id],
        }


async def _child(kind, tenant, object_id, due, *, vk_visibility, expected_analysis_id):
    await _check_socket()
    # This private subprocess is a historical execution witness.
    from app.tasks import schedule_storage

    schedule_storage.PAUSED_DELIVERY_JOBS = frozenset()
    if vk_visibility:
        _require_synthetic_vk()
    elif settings.VK_SERVICE_KEY:
        raise RuntimeError("unexpected VK configuration for non-resolving contender")
    with tenant_scope(tenant):
        if kind == "worker":
            assert vk_visibility and type(expected_analysis_id) is int and expected_analysis_id > 0
            inputs = await _visible_worker_input(tenant, object_id, due, expected_analysis_id)
            if not _expected_worker_input(inputs):
                _report(kind=kind, status="fixture_visibility_mismatch", inputs=inputs, deliveries=0, model=0)
                return
            send = AsyncMock(return_value={"outcome": "sent", "message_id": f"synthetic-{object_id}"})
            registry.get_channel = lambda channel: SimpleNamespace(send_part=send) if channel == "telegram" else None
            summarize = AsyncMock(return_value=(None, {"cost": None}))
            builder._summarize = summarize
            result = (await _execute(object_id, clock=due)).get("result")
            status = result.get("status") if isinstance(result, dict) else None
            batch = await _committed_worker_batch(tenant, object_id, due, expected_analysis_id)
            _report(
                kind=kind,
                status=status if status in {"sent", "skipped", "failed"} else "unknown",
                inputs=inputs,
                batch=batch,
                deliveries=send.await_count,
                model=summarize.await_count,
            )
            return

        assert kind in {"legacy", "native"}
        async with async_session_maker() as db:
            if kind == "legacy":
                old = await db.scalar(select(AgentTask).filter_by(tenant_id=tenant, id=object_id, is_active=True))
                assert old is not None and old.next_run_at == due
            else:
                new = await db.scalar(select(DigestSubscription).filter_by(tenant_id=tenant, id=object_id))
                assert new is not None and new.native_due_at == due and new.protected_handoff["mode"] == "native"
        # The observation session is already closed. The parent explicitly
        # releases this independent process; nothing depends on a sleep.
        _report(kind="armed", observed=due.isoformat())
        assert sys.stdin.buffer.readline() == RELEASE

        trace = AdmissionTrace()
        previous_trace = sys.gettrace()
        assert previous_trace is None, "isolated child must not stack admission tracers"
        sys.settrace(trace)
        try:
            if kind == "legacy":
                result = await LegacyAdmission()._admit_task_run(
                    object_id,
                    now=due,
                    scheduled=True,
                    expected_next_run_at=due,
                    timezone_name=ZONE,
                    _scheduled_digest=True,
                )
                _report(
                    kind=kind,
                    enqueued=int(result is not None and result.get("job") is not None),
                    workspace_acquired=trace.workspace_acquired,
                )
            else:
                flags_match = (
                    settings.DIGEST_PROTECTED_HANDOFF_ENABLED
                    and settings.DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED
                    and settings.PERSONAL_BILLING_ENABLED
                    and not settings.USER_SERVICE_PLANS_ENABLED
                )
                result = await tick_tenant(tenant, now=due, tz=ZONE, protected_digest_subscription_id=object_id)
                _report(
                    kind=kind,
                    due=result["due"],
                    failed=result["failed"],
                    enqueued=result["enqueued"],
                    hold=trace.hold,
                    sqlstate=trace.sqlstate,
                    flags_match=flags_match,
                )
        finally:
            sys.settrace(previous_trace)


@dataclass
class Child:
    process: asyncio.subprocess.Process
    stderr_tail: bytearray
    stderr_reader: asyncio.Task

    @property
    def pid(self):
        return self.process.pid


async def _capture_stderr(stream, tail):
    while chunk := await stream.read(2048):
        tail.extend(chunk)
        del tail[:-STDERR_LIMIT]


@asynccontextmanager
async def _spawn(kind, tenant, object_id, due, *, fixture_pii_key, vk_visibility=False, expected_analysis_id=None):
    _private_settings()
    vk_env = {}
    if vk_visibility:
        _require_synthetic_vk()
        vk_env = {
            "VK_SERVICE_KEY": VK_FIXTURE_KEY,
            "VK_SERVICE_METHOD_GRANTS": json.dumps(VK_FIXTURE_METHODS),
            "VK_SERVICE_METHOD_SCOPES": json.dumps(VK_FIXTURE_SCOPES),
            "VK_SERVICE_GRANTED_SCOPES": "[]",
        }
    # Do not copy caller credentials or start the full service/worker fleet.
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        kind,
        str(tenant),
        str(object_id),
        due.isoformat(),
        "vk-fixture" if vk_visibility else "no-vk",
        str(expected_analysis_id) if expected_analysis_id is not None else "-",
        cwd=ROOT,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={
            "PATH": os.defpath,
            "PYTHONPATH": str(ROOT),
            "DB_SCHEMA": SCHEMA,
            "DB_POOL": "null",
            "POSTGRES_URL": str(settings.POSTGRES_URL),
            "SECRET_KEY": SECRET,
            "PII_ENCRYPTION_KEYS": fixture_pii_key,
            "PERSONAL_BILLING_ENABLED": "true",
            "USER_SERVICE_PLANS_ENABLED": "false",
            "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED": "true",
            "DIGEST_PROTECTED_HANDOFF_ENABLED": "true",
            **vk_env,
        },
    )
    tail = bytearray()
    reader = asyncio.create_task(_capture_stderr(process.stderr, tail))
    try:
        yield Child(process, tail, reader)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(process.wait(), timeout=TIMEOUT)
        finally:
            await asyncio.wait_for(reader, timeout=TIMEOUT)


async def _read_report(child):
    while line := await child.process.stdout.readline():
        decoded = line.decode(errors="replace")
        if decoded.startswith(PREFIX):
            result = json.loads(decoded[len(PREFIX) :])
            assert result["pid"] == child.pid
            return result
    return None


async def _completed(child, *, initial=None, report_received=False):
    """Collect exit, protocol result and bounded stderr even for a failed child."""
    report = initial
    error = None

    async def collect():
        nonlocal report
        if not report_received:
            report = await _read_report(child)
        # Do not retain logs or let trailing stdout fill the child's pipe.
        while await child.process.stdout.read(4096):
            pass
        await child.process.wait()
        await asyncio.shield(child.stderr_reader)

    try:
        await asyncio.wait_for(collect(), timeout=TIMEOUT)
    except (ValueError, AssertionError, KeyError, TypeError, TimeoutError) as exc:
        error = type(exc).__name__
    return {
        "pid": child.pid,
        "exit": child.process.returncode,
        "report": report,
        "harness_error": error,
        "stderr_tail": child.stderr_tail.decode(errors="replace"),
    }


def _require_reports(outcomes, expected):
    # Include all contenders, not just whichever pipe failed first.
    assert all(
        item["exit"] == 0
        and item["harness_error"] is None
        and item["report"] is not None
        and item["report"].get("kind") == kind
        for item, kind in zip(outcomes, expected, strict=True)
    ), outcomes
    return [item["report"] for item in outcomes]


async def _armed(child):
    report = await asyncio.wait_for(_read_report(child), timeout=TIMEOUT)
    if report is not None and report["kind"] == "armed":
        return report
    # Preserve startup exceptions/exit and stderr as well as post-release failures.
    result = await _completed(child, initial=report, report_received=True)
    return _require_reports([result], ["armed"])[0]


async def _release(children):
    for child in children:
        try:
            child.process.stdin.write(RELEASE)
        except (BrokenPipeError, ConnectionResetError):
            pass
    # An early crash can close a pipe. Still release and collect the other
    # contenders; a broken pipe does not satisfy that child's result check.
    outcomes = await asyncio.gather(*(child.process.stdin.drain() for child in children), return_exceptions=True)
    for outcome in outcomes:
        if isinstance(outcome, BaseException) and not isinstance(outcome, (BrokenPipeError, ConnectionResetError)):
            raise outcome


async def _digest_jobs(tenant):
    async with async_session_maker() as db:
        rows = await db.scalars(
            select(Job).filter_by(tenant_id=tenant, job_type="digest.subscription").order_by(Job.id)
        )
        return [(row.id, row.agent_task_id, row.status) for row in rows]


async def _unconsumed_first_window(case):
    """Fresh read of exact protected state with no queued or persisted digest effect."""
    async with async_session_maker() as db:
        sub = await db.scalar(select(DigestSubscription).filter_by(tenant_id=case.tenant, id=case.sid))
        alias = await db.scalar(select(AgentTask).filter_by(tenant_id=case.tenant, id=case.schedule_id))
        assert sub is not None and alias is not None
        assert sub.is_active and sub.native_due_at == case.due and sub.native_last_job_id is None
        assert sub.last_sent_at is None and sub.last_analysis_id is None and sub.last_error is None
        assert sub.native_epoch and sub.protected_handoff["mode"] == "native"
        assert sub.schedule_id == alias.id and alias.is_active is False and alias.next_run_at is None
        for query in (
            select(Job.id).filter_by(tenant_id=case.tenant, job_type="digest.subscription"),
            select(DigestSubscriptionOccurrence.job_id).filter_by(tenant_id=case.tenant, subscription_id=case.sid),
            select(DigestSubscriptionBatch.id).filter_by(tenant_id=case.tenant, subscription_id=case.sid),
            select(DigestRun.id).filter_by(tenant_id=case.tenant),
        ):
            assert await db.scalar(query.limit(1)) is None
        approval = sha256(json.dumps([sub.native_epoch, sub.protected_handoff], sort_keys=True).encode()).digest()
        return (
            sub.tenant_id,
            sub.id,
            sub.task_id,
            sub.creator_id,
            sub.schedule_id,
            sub.native_due_at,
            sub.native_timezone,
            approval,
        )


def _workspace_busy(row):
    return (
        row.get("flags_match") is True
        and (row.get("due"), row.get("failed"), row.get("enqueued")) == (0, 1, 0)
        and row.get("hold") == "workspace_nowait"
        and row.get("sqlstate") == "55P03"
    )


async def test_process_restart_has_one_confirmed_writer_against_a_stale_legacy_producer(protected, workspace):
    await _check_socket()
    _require_synthetic_vk()
    # The explicit workspace fixture generates this single ephemeral key before
    # protected prepares the encrypted task, plan and admitted-input snapshot.
    # Do not load the caller's environment or mint unrelated keys in children.
    fixture_pii_key = settings.PII_ENCRYPTION_KEYS
    if not fixture_pii_key or "," in fixture_pii_key:
        raise RuntimeError("one synthetic workspace encryption key is required")
    first, second = protected.due, protected.due + timedelta(days=1)
    first_path = "immediate_winner"
    legacy_workspace_lock = None
    for instant in (first, second):
        retry_after_drain = False
        first_window = None
        async with AsyncExitStack() as stack:
            old = None
            if instant == first:
                old = await stack.enter_async_context(
                    _spawn("legacy", protected.tenant, protected.schedule_id, first, fixture_pii_key=fixture_pii_key)
                )
                assert (await _armed(old))["observed"] == first.isoformat()
                await _stage(protected, workspace)
                first_window = await _unconsumed_first_window(protected)
            # Resolution in ordinary source policy is also needed to recheck
            # the settled first batch before admitting the second window.
            a = await stack.enter_async_context(
                _spawn(
                    "native",
                    protected.tenant,
                    protected.sid,
                    instant,
                    fixture_pii_key=fixture_pii_key,
                    vk_visibility=instant == second,
                )
            )
            b = await stack.enter_async_context(
                _spawn(
                    "native",
                    protected.tenant,
                    protected.sid,
                    instant,
                    fixture_pii_key=fixture_pii_key,
                    vk_visibility=instant == second,
                )
            )
            for process in (a, b):
                assert (await _armed(process))["observed"] == instant.isoformat()
            participants = (a, b) if old is None else (old, a, b)
            assert len({p.pid for p in participants} | {os.getpid()}) == len(participants) + 1
            await _release(participants)
            outcomes = await asyncio.gather(*(_completed(child) for child in participants))
            expected = ["native", "native"] if old is None else ["legacy", "native", "native"]
            results = _require_reports(outcomes, expected)
            if old is not None:
                assert results[0]["enqueued"] == 0, outcomes
                legacy_workspace_lock = results[0]["workspace_acquired"]
            candidates = results[-2:]
            assert all(row["flags_match"] for row in candidates), outcomes
            if old is not None and all(_workspace_busy(row) for row in candidates):
                # Every outcome returned only after the child exited cleanly.
                retry_after_drain = True
            else:
                assert sorted(row["enqueued"] for row in candidates) == [0, 1], outcomes

        if retry_after_drain:
            first_path = "both_workspace_nowait_then_one_retry"
            # Distinguish legitimate contention from a dropped occurrence or
            # changed approval before one fresh, same-slot scheduler attempt.
            unchanged_window = await _unconsumed_first_window(protected) == first_window
            assert unchanged_window, "first protected window changed while both contenders held"
            async with _spawn(
                "native", protected.tenant, protected.sid, instant, fixture_pii_key=fixture_pii_key
            ) as retry:
                assert (await _armed(retry))["observed"] == instant.isoformat()
                await _release([retry])
                retried = [await _completed(retry)]
                winner = _require_reports(retried, ["native"])[0]
                assert winner["flags_match"] and (winner["due"], winner["failed"], winner["enqueued"]) == (
                    1,
                    0,
                    1,
                ), retried

        jobs = await _digest_jobs(protected.tenant)
        assert [row[1:] for row in jobs] == (
            [(None, "pending")] if instant == first else [(None, "done"), (None, "pending")]
        )
        # Every producer has exited before this worker is started; the next
        # iteration starts all new producers and reopens the persisted cursor.
        expected_analysis_id = protected.analysis_id if instant == first else protected.later[0]
        async with _spawn(
            "worker",
            protected.tenant,
            jobs[-1][0],
            instant,
            fixture_pii_key=fixture_pii_key,
            vk_visibility=True,
            expected_analysis_id=expected_analysis_id,
        ) as worker:
            outcomes = [await _completed(worker)]
            outcome = _require_reports(outcomes, ["worker"])[0]
            assert _expected_worker_input(outcome["inputs"]), outcomes
            assert (outcome["status"], outcome["deliveries"], outcome["model"]) == ("sent", 1, 0), outcomes
            assert outcome["batch"] == {"status": "sent", "analyses": 1, "expected_analysis": True}, outcomes

    history = await _native_history(protected)
    assert [row[0][3] for row in history] == [first, second]
    assert [row[1][1:4] for row in history] == [("done", None, None)] * 2
    assert [row[2][-1] for row in history] == [[protected.analysis_id], [protected.later[0]]]
    async with async_session_maker() as db:
        sub = await db.get(DigestSubscription, protected.sid)
        alias = await db.get(AgentTask, protected.schedule_id)
        assert sub.native_due_at == second + timedelta(days=1)
        assert sub.native_last_job_id == history[-1][0][0]
        assert alias.is_active is False and alias.next_run_at is None
    print(f"T98 process witness: {first_path}; stale legacy workspace lock observed={legacy_workspace_lock}")


async def _entry(args):
    try:
        kind, tenant_id, object_id, due, scope, expected = args
        assert scope in {"vk-fixture", "no-vk"}
        await _child(
            kind,
            int(tenant_id),
            int(object_id),
            datetime.fromisoformat(due),
            vk_visibility=scope == "vk-fixture",
            expected_analysis_id=None if expected == "-" else int(expected),
        )
    except Exception as exc:
        # Keep a structured diagnosis apart from framework logs, and let the
        # original traceback and nonzero exit reach the parent as well.
        frame = extract_tb(exc.__traceback__)[-1]
        _report(
            kind="error", phase=args[0], exception=type(exc).__name__, at=f"{Path(frame.filename).name}:{frame.lineno}"
        )
        raise
    finally:
        await async_engine.dispose()


if __name__ == "__main__":
    asyncio.run(_entry(sys.argv[1:]))
