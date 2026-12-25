"""Same-binary Inbox contenders and restart on one disposable ordinary-shaped PostgreSQL."""

import asyncio
import json
import os
import socket
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.core.database import async_engine, async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import Job, MorningBriefOccurrence, MorningBriefSettings, Notification, NotificationDelivery
from app.models.billing.billing import PersonalBillingAccount
from app.models.managers.job_manager import JobManager
from app.models.notifications.morning_brief import MorningBriefWriter
from app.services.notifications.messenger import messenger_service
from app.services.social import protected_brief_handoff as protected
from app.services.social.native_brief_intent import NATIVE_EVENT
from app.services.social.native_morning_brief import JOB_TYPE
from tests.shared.fixtures.personal_workspace import personal_world as personal_world
from tests.shared.legacy_admission import LegacyAdmission
from tests.shared.legacy_brief_dispatch import execute_comparison_job
from tests.shared.legacy_schedules import AgentTask
from tests.social.test_p20_t02_schedule_db import brief_world as brief_world
from tests.social.test_p20_t02_schedule_db import owner_scope
from tests.social.test_p22_t98_brief_custody_db import DUE, LATE, NEXT
from tests.social.test_p22_t98_brief_writer_db import _opened
from tests.social.test_p22_t98_protected_brief_db import DAY, THIRD, _alias, _enroll, _reverse
from tests.social.test_p22_t98_protected_brief_db import lane as lane
from tests.social.test_p22_t98_protected_brief_db import protected_target as inbox_target
from tests.support.schema_guard import require_isolated_schema

# Re-export the existing pytest fixture graph, qualified by the guard below.
__all__ = ["personal_world", "brief_world", "lane", "inbox_target"]

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
ROOT = Path(__file__).resolve().parents[2]
SCHEMA = "t98_protected_drill"
SECRET = "t98-process-witness-synthetic-v1"
LEGACY = "social.brief"
PREFIX = b"T98_INBOX_PROCESS "
GO = b"admit\n"
TIMEOUT = 35


def _private_settings():
    url = make_url(settings.POSTGRES_URL)
    host = url.query.get("host")
    assert settings.DB_SCHEMA == SCHEMA and settings.SECRET_KEY == SECRET
    assert url.drivername == "postgresql+asyncpg" and url.host is None and url.port is None
    assert isinstance(host, str) and Path(host).is_absolute()


async def _private_socket():
    _private_settings()
    async with async_session_maker() as db:
        assert await db.scalar(text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''"))


@pytest.fixture
async def process_socket():
    assert require_isolated_schema() == SCHEMA
    await _private_socket()


@pytest.fixture
def protected_target(process_socket, inbox_target):
    """Check the exact private fixture socket before building the owned workspace."""


def _only_unix():
    class UnixSocket(socket.socket):
        def __init__(self, family=-1, type=-1, proto=-1, fileno=None):
            if family not in (-1, socket.AF_UNIX) or (family == -1 and fileno is None):
                raise AssertionError("Inbox witness denies non-Unix sockets")
            super().__init__(family, type, proto, fileno)
            if self.family != socket.AF_UNIX:
                self.close()
                raise AssertionError("Inbox witness denies non-Unix sockets")

    def deny_name_lookup(*args, **kwargs):
        raise AssertionError("Inbox witness denies IP name resolution")

    socket.socket = UnixSocket
    socket.getaddrinfo = socket.gethostbyname = socket.gethostbyname_ex = deny_name_lookup


def _report(kind, **values):
    print(PREFIX.decode() + json.dumps({"pid": os.getpid(), "kind": kind, **values}), flush=True)


async def _child(kind, tenant, object_id, due, clock):
    await _private_socket()
    # This private subprocess is a historical execution witness.
    from app.tasks import schedule_storage

    schedule_storage.PAUSED_DELIVERY_JOBS = frozenset()
    # The parent supplies an allowlist, not its ambient env or working credentials.
    assert settings.BRIEF_PROTECTED_HANDOFF_ENABLED and settings.NATIVE_MORNING_BRIEF_ENABLED
    assert settings.PERSONAL_BILLING_ENABLED and not settings.USER_SERVICE_PLANS_ENABLED
    assert not settings.BRIEF_WRITER_SELECTOR_ENABLED
    send = AsyncMock(side_effect=AssertionError("Inbox witness denies external sends"))
    messenger_service.send_notification = send

    with tenant_scope(tenant):
        if kind == "worker":
            async with async_session_maker() as db:
                synthetic_job = select(Job.id).where(
                    Job.tenant_id == tenant, Job.id == object_id, Job.job_type.in_((LEGACY, JOB_TYPE))
                )
                assert await db.scalar(synthetic_job) == object_id
            acquired = await JobManager.claim_job(object_id, now=clock)
            assert acquired is not None and acquired.tenant_id == tenant
            assert acquired.job_type in (LEGACY, JOB_TYPE)
            receipt = (await execute_comparison_job(acquired))["result"]
            assert receipt["status"] in ("queued", "skipped")
            send.assert_not_awaited()
            _report(
                kind,
                status=receipt["status"],
                notification_id=receipt.get("notification_id"),
                reason=receipt.get("reason"),
            )
            return

        assert kind in ("legacy", "legacy-replay", "native")
        async with async_session_maker() as db:
            if kind in ("legacy", "legacy-replay"):
                observed = await db.scalar(select(AgentTask).filter_by(tenant_id=tenant, id=object_id, is_active=True))
                assert observed is not None and observed.job_type == LEGACY
                assert observed.next_run_at == (due + DAY if kind == "legacy-replay" else due)
            else:
                observed = await db.scalar(
                    select(MorningBriefSettings).filter_by(
                        tenant_id=tenant, id=object_id, enabled=True, inbox_consent=True
                    )
                )
                assert observed is not None and observed.next_due_at == due
        # Observation transaction is closed. The parent releases real producers
        # together only after all children are armed; there are no timing sleeps.
        _report("armed", due=due.isoformat())
        assert sys.stdin.buffer.readline() == GO
        if kind in ("legacy", "legacy-replay"):
            result = await LegacyAdmission()._admit_task_run(
                object_id, now=clock, scheduled=True, expected_next_run_at=due, timezone_name="Europe/Kirov"
            )
            if result is not None:
                assert result.get("job") is not None and result["job"].agent_task_id == object_id
            job = result["job"].id if result is not None else None
        else:
            job = await protected.tick_settings(tenant, object_id, due, now=clock)
        send.assert_not_awaited()
        _report(kind, job=job)


@asynccontextmanager
async def _spawn(tmp_path, kind, tenant, object_id, due, clock):
    _private_settings()
    # Generated by brief_world, never read a real .env or carry an ambient key.
    pii = settings.PII_ENCRYPTION_KEYS
    assert pii and "," not in pii
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        kind,
        str(tenant),
        str(object_id),
        due.isoformat(),
        clock.isoformat(),
        cwd=tmp_path,
        env={
            "PATH": os.defpath,
            "PYTHONPATH": str(ROOT),
            "DB_SCHEMA": SCHEMA,
            "DB_POOL": "null",
            "POSTGRES_URL": str(settings.POSTGRES_URL),
            "SECRET_KEY": SECRET,
            "PII_ENCRYPTION_KEYS": pii,
            "PERSONAL_BILLING_ENABLED": "true",
            "USER_SERVICE_PLANS_ENABLED": "false",
            "NATIVE_MORNING_BRIEF_ENABLED": "true",
            "BRIEF_PROTECTED_HANDOFF_ENABLED": "true",
            "BRIEF_WRITER_SELECTOR_ENABLED": "false",
        },
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        yield child
    finally:
        if child.returncode is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass
            await asyncio.wait_for(child.communicate(), timeout=TIMEOUT)


async def _armed(child, due):
    async def read():
        while line := await child.stdout.readline():
            if line.startswith(PREFIX):
                return json.loads(line[len(PREFIX) :])
        return None

    value = await asyncio.wait_for(read(), timeout=TIMEOUT)
    if value is None:
        _, stderr = await asyncio.wait_for(child.communicate(), timeout=TIMEOUT)
        pytest.fail(
            f"Child {child.pid} exited {child.returncode} before arming: {stderr[-4000:].decode(errors='replace')}"
        )
    assert value == {"pid": child.pid, "kind": "armed", "due": due.isoformat()}


async def _outcome(child, kind, *, release=False):
    output, stderr = await asyncio.wait_for(child.communicate(GO if release else None), timeout=TIMEOUT)
    reports = [json.loads(line[len(PREFIX) :]) for line in output.splitlines() if line.startswith(PREFIX)]
    assert child.returncode == 0 and len(reports) == 1, (
        kind,
        child.pid,
        child.returncode,
        stderr[-4000:].decode(errors="replace"),
    )
    assert reports[0]["pid"] == child.pid and reports[0]["kind"] == kind
    return reports[0]


async def _fresh(tmp_path, pids, kind, tenant, object_id, due, clock):
    async with _spawn(tmp_path, kind, tenant, object_id, due, clock) as child:
        assert child.pid not in pids
        pids.add(child.pid)
        if kind != "worker":
            await _armed(child, due)
        return await _outcome(child, kind, release=kind != "worker")


async def _jobs(tenant):
    async with async_session_maker() as db:
        return list(
            await db.scalars(
                select(Job).where(Job.tenant_id == tenant, Job.job_type.in_((LEGACY, JOB_TYPE))).order_by(Job.id)
            )
        )


async def test_inbox_process_contenders_restart_restore_and_payer_revocation(lane, tmp_path):
    case = lane
    alias, prior = await _alias(case, predecessor=True)
    pids = {os.getpid()}
    async with AsyncExitStack() as stack:
        stale = await stack.enter_async_context(_spawn(tmp_path, "legacy", case.tenant, alias.id, DUE, LATE))
        await _armed(stale, DUE)
        sid = await _enroll(case, alias)
        a, b = [
            await stack.enter_async_context(_spawn(tmp_path, "native", case.tenant, sid, DUE, LATE)) for _ in range(2)
        ]
        await asyncio.gather(_armed(a, DUE), _armed(b, DUE))
        assert len(pids | {stale.pid, a.pid, b.pid}) == 4
        pids |= {stale.pid, a.pid, b.pid}
        reports = await asyncio.gather(
            _outcome(stale, "legacy", release=True),
            _outcome(a, "native", release=True),
            _outcome(b, "native", release=True),
            return_exceptions=True,
        )
        assert all(isinstance(report, dict) for report in reports), reports
        old, *candidates = reports
    assert old["job"] is None
    winners = [row["job"] for row in candidates if row["job"] is not None]
    assert len(winners) == 1, candidates
    first_job = winners[0]
    assert [(row.agent_task_id, row.status) for row in await _jobs(case.tenant)] == [
        (alias.id, "done"),
        (None, "pending"),
    ]

    first = await _fresh(tmp_path, pids, "worker", case.tenant, first_job, DUE, LATE)
    second_admission = await _fresh(tmp_path, pids, "native", case.tenant, sid, NEXT, LATE + DAY)
    second_job = second_admission["job"]
    assert second_job is not None and second_job != first_job
    second = await _fresh(tmp_path, pids, "worker", case.tenant, second_job, NEXT, LATE + DAY)
    assert first["status"] == second["status"] == "queued"

    assert await _reverse(case) == sid
    async with async_session_maker() as db:
        selected = await db.get(MorningBriefWriter, (case.tenant, case.user))
        saved = await db.get(AgentTask, alias.id)
        assert (selected.writer, selected.generation, selected.next_due_at, selected.claim_job_id) == (
            "legacy",
            2,
            THIRD,
            None,
        )
        assert saved.is_active and saved.next_run_at == THIRD and saved.payload == alias.payload
    resumed = await _fresh(tmp_path, pids, "legacy", case.tenant, alias.id, THIRD, LATE + 2 * DAY)
    resumed_job = resumed["job"]
    assert resumed_job is not None
    duplicate = await _fresh(tmp_path, pids, "legacy-replay", case.tenant, alias.id, THIRD, LATE + 2 * DAY)
    assert duplicate["job"] is None
    restored = await _fresh(tmp_path, pids, "worker", case.tenant, resumed_job, THIRD, LATE + 2 * DAY)
    assert restored["status"] == "queued"

    # Acquire the next legacy occurrence while eligible, then revoke the actual
    # payer in a committed transaction before another process acquires its job.
    fourth, fourth_clock = THIRD + DAY, LATE + 3 * DAY
    admitted = await _fresh(tmp_path, pids, "legacy", case.tenant, alias.id, fourth, fourth_clock)
    revoked_job = admitted["job"]
    assert revoked_job is not None
    with owner_scope(case.world):
        async with async_session_maker() as db, db.begin():
            payer = await db.scalar(
                select(PersonalBillingAccount).filter_by(id=case.accounts[0], user_id=case.user).with_for_update()
            )
            assert payer is not None and payer.is_active
            payer.is_active = False
    denied = await _fresh(tmp_path, pids, "worker", case.tenant, revoked_job, fourth, fourth_clock)
    assert (denied["status"], denied["reason"], denied["notification_id"]) == (
        "skipped",
        "actor_or_source_access_revoked",
        None,
    )
    blocked = await _fresh(tmp_path, pids, "legacy", case.tenant, alias.id, fourth + DAY, fourth_clock + DAY)
    assert blocked["job"] is None

    async with async_session_maker() as db:
        slots = list(
            await db.scalars(
                select(MorningBriefOccurrence)
                .filter_by(tenant_id=case.tenant, settings_id=sid)
                .order_by(MorningBriefOccurrence.due_at)
            )
        )
        assert [(s.due_at, s.job_id, s.notification_id) for s in slots] == [
            (DUE, first_job, first["notification_id"]),
            (NEXT, second_job, second["notification_id"]),
        ]
        assert await db.scalar(select(NotificationDelivery.id).filter_by(tenant_id=case.tenant).limit(1)) is None
        actual_ids = set(
            await db.scalars(
                select(Notification.id).where(
                    Notification.tenant_id == case.tenant,
                    Notification.related_entity_type.in_(("social_morning_brief", NATIVE_EVENT)),
                )
            )
        )
    expected_ids = [prior, first["notification_id"], second["notification_id"], restored["notification_id"]]
    assert None not in expected_ids and len(set(expected_ids)) == 4
    assert actual_ids == set(expected_ids)
    jobs = await _jobs(case.tenant)
    assert [row.id for row in jobs[1:]] == [first_job, second_job, resumed_job, revoked_job]
    assert [row.status for row in jobs] == ["done"] * 5
    assert [row.result.get("notification_id") for row in jobs] == [*expected_ids, None]
    with owner_scope(case.world):
        for notification, origin, due in zip(
            expected_ids,
            [
                ("social_morning_brief", alias.id),
                (NATIVE_EVENT, slots[0].id),
                (NATIVE_EVENT, slots[1].id),
                ("social_morning_brief", alias.id),
            ],
            [DUE - DAY, DUE, NEXT, THIRD],
            strict=True,
        ):
            await _opened(case.tenant, case.user, notification, expected_origin=origin, due=due)
    print(
        "T98 Inbox process: one native winner, two settled native windows, one restored legacy predecessor, revocation denied"
    )


async def _entry():
    try:
        kind, tenant, object_id, due, clock = sys.argv[1:]
        await _child(kind, int(tenant), int(object_id), datetime.fromisoformat(due), datetime.fromisoformat(clock))
    finally:
        await async_engine.dispose()


if __name__ == "__main__":
    _only_unix()
    asyncio.run(_entry())
