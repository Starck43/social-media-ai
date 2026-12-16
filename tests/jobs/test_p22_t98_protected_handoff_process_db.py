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
from app.core.tenant_context import tenant_scope
from app.models import AgentTask, DigestRun, DigestSubscription, DigestSubscriptionBatch, Job
from app.models.notifications.digest_subscription import DigestSubscriptionOccurrence
from app.services.digest import builder, protected_handoff
from app.services.planner.tasks import PlannerUnavailable
from app.tasks.runner import tick_tenant
from tests.jobs.test_p22_t55_digest_subscriptions_db import delivery as delivery
from tests.jobs.test_p22_t55_digest_subscriptions_db import expire_owned_admission_audit as expire_owned_admission_audit
from tests.jobs.test_p22_t98_digest_custody_db import ZONE, _execute, _native_history
from tests.jobs.test_p22_t98_protected_handoff_db import _stage
from tests.jobs.test_p22_t98_protected_handoff_db import protected as protected

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
SCHEMA = "t98_protected_drill"
SECRET = "t98-process-witness-synthetic-v1"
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


async def _child(kind, tenant, object_id, due):
    await _check_socket()
    with tenant_scope(tenant):
        if kind == "worker":
            send = AsyncMock(return_value={"outcome": "sent", "message_id": f"synthetic-{object_id}"})
            registry.get_channel = lambda channel: SimpleNamespace(send_part=send) if channel == "telegram" else None
            summarize = AsyncMock(return_value=(None, {"cost": None}))
            builder._summarize = summarize
            result = (await _execute(object_id, clock=due))["result"]
            _report(kind=kind, status=result["status"], deliveries=send.await_count, model=summarize.await_count)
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
                result = await AgentTask.objects._admit_task_run(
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
async def _spawn(kind, tenant, object_id, due, *, fixture_pii_key):
    _private_settings()
    # Do not copy caller credentials or start the full service/worker fleet.
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        kind,
        str(tenant),
        str(object_id),
        due.isoformat(),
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
            a = await stack.enter_async_context(
                _spawn("native", protected.tenant, protected.sid, instant, fixture_pii_key=fixture_pii_key)
            )
            b = await stack.enter_async_context(
                _spawn("native", protected.tenant, protected.sid, instant, fixture_pii_key=fixture_pii_key)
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
        async with _spawn("worker", protected.tenant, jobs[-1][0], instant, fixture_pii_key=fixture_pii_key) as worker:
            outcomes = [await _completed(worker)]
            outcome = _require_reports(outcomes, ["worker"])[0]
            assert (outcome["status"], outcome["deliveries"], outcome["model"]) == ("sent", 1, 0), outcomes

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
        kind, tenant_id, object_id, due = args
        await _child(kind, int(tenant_id), int(object_id), datetime.fromisoformat(due))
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
