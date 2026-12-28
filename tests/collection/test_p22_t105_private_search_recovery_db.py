"""One canonical private lane, real PostgreSQL logins, synthetic attestations only."""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.models import CollectedItem, Job, Platform, SocialSource
from app.models.planner import TaskPlanBinding, TaskRun, TaskTrigger
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_run_triggers import task_trigger_service
from app.services.task_search_batches import _encode
from app.types import PlatformType, SourceType
from tests.collection.test_p22_t105_private_search_history_db import D0, _history
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

# Supplied by the synthetic schedule witness. No cron or clock reconstruction.
D1 = datetime(2035, 1, 4, 9, tzinfo=timezone.utc)
SCRIPT = Path(__file__).parents[2] / "scripts/rehearse_private_search_recovery.sql"
RESERVE = "SELECT test_schema.t105_reserve($1)"
TEARDOWN = """
    DROP FUNCTION test_schema.t105_reserve(uuid);
    DROP VIEW test_schema.t105_review, test_schema.t105_history;
    DROP TABLE test_schema.t105_reservation, test_schema.t105_withdrawn, test_schema.t105_revoked,
        test_schema.t105_decision, test_schema.t105_consent, test_schema.t105_settlement, test_schema.t105_checkpoint;
    REVOKE USAGE ON SCHEMA test_schema FROM t105_clock, t105_accounting, t105_issuer,
        t105_reviewer, t105_operator, t105_broker;
    DROP ROLE t105_clock, t105_accounting, t105_issuer, t105_reviewer, t105_operator, t105_broker;
"""


@asynccontextmanager
async def _login(role=None):
    target = make_url(settings.POSTGRES_URL)
    socket = os.environ["T105_HISTORY_SOCKET"]
    assert require_isolated_schema() == "test_schema" and target.host is None
    assert target.database == "t105_history" and target.query == {"host": socket}
    assert Path(socket).is_absolute()
    name = f"t105_{role}" if role else target.username
    db = await asyncpg.connect(host=socket, port=5432, user=name, database=target.database, command_timeout=5)
    try:
        assert await db.fetchval(
            """
            SELECT current_database() = 't105_history' AND inet_server_addr() IS NULL
              AND current_setting('listen_addresses') = ''
              AND current_setting('cluster_name') = 't105_private_history'
              AND session_user = $1
        """,
            name,
        )
        if role is None:
            assert await db.fetchval("SHOW unix_socket_directories") == socket
        yield db
    finally:
        await db.close()


@pytest.fixture(autouse=True)
async def _broker():
    if not os.environ.get("T105_HISTORY_SOCKET"):
        pytest.skip("dedicated T105 drill not requested")
    async with _login() as admin:
        await admin.execute(SCRIPT.read_text())
    try:
        yield
    finally:
        async with _login() as admin:
            await admin.execute(TEARDOWN)


async def _seed(workspace, status):
    tenant, actor = workspace.tenants[0].id, workspace.user.id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Private recovery"))
        key = dict(tenant_id=tenant, task_id=task.id, revision=1)
        async with async_session_maker() as db, db.begin():
            trigger, run, job = await _history(db, key, actor, status=status)
            row = await db.get(Job, job)
            row.attempts, row.started_at, row.finished_at = 1, D0, D0 + timedelta(seconds=1)
            private = SocialSource(
                tenant_id=tenant,
                owner_card_id=task.id,
                owner_user_id=actor,
                lane_private=True,
                is_active=False,
                platform_id=await db.scalar(select(Platform.id).filter_by(platform_type=PlatformType.VK)),
                source_type=SourceType.SEARCH,
                external_id="original",
                params={"query": "synthetic"},
                name="Private",
            )
            db.add(private)
            await db.flush()
            db.add(TaskPlanBinding(**key, name="vk", kind="social_source", source_id=private.id))
            db.add(CollectedItem(tenant_id=tenant, source_id=private.id, run_id=job, content_hash="c" * 64))
    async with _login() as admin:
        history = await admin.fetchrow("SELECT * FROM test_schema.t105_history WHERE source_id = $1", private.id)
        assert (history["run_id"], history["job_id"], history["trigger_id"], history["d0"]) == (run, job, trigger, D0)
        return history


async def _reserve(ticket):
    async with _login("operator") as db:
        return await db.fetchval(RESERVE, ticket)


async def _attest(history, case):
    checkpoint, generation, ledger, ticket = (uuid4() for _ in range(4))
    principal, run, job, item = (history[k] for k in ("principal_id", "run_id", "job_id", "item_id"))
    async with _login("clock") as db:
        await db.execute(
            "INSERT INTO test_schema.t105_checkpoint VALUES ($1,$2,$3,$4,$5,$6,$7,41,42)",
            checkpoint,
            history["tenant_id"] + (case == "tenant"),
            history["source_id"],
            history["pin"],
            D0,
            D1,
            case != "uncertain",
        )
    # No receipt, no consent, no ticket. Even an existing terminal Job is insufficient.
    assert not await _reserve(ticket)
    async with _login("accounting") as db:
        stmt = "INSERT INTO test_schema.t105_settlement VALUES ($1,$2,$3,$4,$5,$6,$7,$8)"
        await db.execute(
            stmt,
            ledger,
            checkpoint,
            run,
            job,
            principal + (case == "payer"),
            item,
            "unknown" if case == "unsettled" else "settled",
            int(case == "charge"),
        )
        if case == "conflict":
            await db.execute(stmt, uuid4(), checkpoint, run, job, principal, item, "unknown", 0)
    async with _login("issuer") as db:
        stmt = """INSERT INTO test_schema.t105_consent VALUES
                  ($1,$2,$3,$4,$5,$6,$7,clock_timestamp() + $8::interval)"""
        await db.execute(
            stmt,
            generation,
            checkpoint,
            principal + (case == "principal"),
            41 + (case == "subject"),
            42 + (case == "application"),
            "wall.get" if case == "method" else "newsfeed.search",
            "other-scope" if case == "scope" else "synthetic-private-search",
            timedelta(minutes=-5 if case == "expired_grant" else 5),
        )
    assert not await _reserve(ticket)
    async with _login("reviewer") as db:
        await db.execute(
            "INSERT INTO test_schema.t105_decision VALUES ($1,$2,$3,$4,clock_timestamp() + $5::interval)",
            ticket,
            checkpoint,
            generation,
            ledger,
            timedelta(minutes=-5 if case == "expired" else 5),
        )
        if case == "withdrawn":
            await db.execute("INSERT INTO test_schema.t105_withdrawn VALUES ($1)", ticket)
    async with _login("issuer") as db:
        if case == "revoked":
            await db.execute("INSERT INTO test_schema.t105_revoked VALUES ($1)", generation)
        if case in ("rotation", "revoked_successor"):
            successor = uuid4()
            await db.execute(
                stmt,
                successor,
                checkpoint,
                principal,
                41,
                42,
                "newsfeed.search",
                "synthetic-private-search",
                timedelta(minutes=5),
            )
            if case == "revoked_successor":
                await db.execute("INSERT INTO test_schema.t105_revoked VALUES ($1)", successor)
    return ticket


async def _tick(workspace, history):
    with workspace.scope(), permission_scope(None):
        assert await task_trigger_service.tick(history["tenant_id"], D1) == {"due": 0, "enqueued": 0, "failed": 0}
        async with async_session_maker() as db:
            source = await db.get(SocialSource, history["source_id"])
            assert source.lane_private and not source.is_active
            trigger = await db.get(TaskTrigger, history["trigger_id"])
            assert not trigger.enabled and trigger.next_due_at is None
            runs = list(await db.scalars(select(TaskRun).filter_by(trigger_id=trigger.id)))
            assert [(r.id, r.job_id, r.occurrence_at) for r in runs] == [(history["run_id"], history["job_id"], D0)]
            if runs[0].status == "done":
                assert runs[0].checkpoint_encrypted is None and runs[0].result == {"history_expired": True}
            else:
                assert runs[0].checkpoint_encrypted


@pytest.mark.parametrize(
    "case",
    [
        "unknown",
        "unsettled",
        "conflict",
        "uncertain",
        "payer",
        "charge",
        "tenant",
        "principal",
        "subject",
        "application",
        "method",
        "scope",
        "expired",
        "expired_grant",
        "revoked",
        "rotation",
        "revoked_successor",
        "withdrawn",
        "version",
        "membership",
        "claimed",
    ],
)
async def test_recovery_holds_without_consuming_checkpoint(workspace, case):
    history = await _seed(workspace, "unknown" if case == "unknown" else "done")
    ticket = await _attest(history, case)
    await _tick(workspace, history)
    async with _login() as admin:
        if case == "version":
            await admin.execute(
                "UPDATE test_schema.tasks SET version=version+1 WHERE tenant_id=$1", history["tenant_id"]
            )
        if case == "membership":
            await admin.execute(
                "UPDATE test_schema.tenant_users SET is_active=false WHERE tenant_id=$1", history["tenant_id"]
            )
        if case == "claimed":
            await admin.execute(
                """INSERT INTO test_schema.task_runs
                (tenant_id,task_id,revision,trigger_id,occurrence_at,fingerprint,principal_id,payer_user_id,
                 status,effective_at,admitted_inputs_encrypted)
                SELECT tenant_id,task_id,revision,trigger_id,$1,fingerprint,principal_id,payer_user_id,
                       'pending',$1,admitted_inputs_encrypted FROM test_schema.task_runs WHERE id=$2""",
                D1,
                history["run_id"],
            )
        before = await admin.fetchrow("SELECT * FROM test_schema.t105_checkpoint")
        assert not await _reserve(ticket)
        assert await admin.fetchrow("SELECT * FROM test_schema.t105_checkpoint") == before
        assert before["d1"] == D1 and not await admin.fetchval("SELECT count(*) FROM test_schema.t105_reservation")


async def _restart_if_requested():
    # An external owner may restart its own disposable cluster here. The
    # test never starts or stops a server and verifies an actual restart.
    if os.environ.get("T105_RESTART") == "1":
        async with _login() as admin:
            started = await admin.fetchval("SELECT pg_postmaster_start_time()")
        marker = Path(os.environ["T105_HISTORY_SOCKET"]) / "restart-requested"
        marker.touch(exist_ok=False)
        async with asyncio.timeout(30):
            while marker.exists():
                await asyncio.sleep(0.1)
        async with _login() as admin:
            assert await admin.fetchval("SELECT pg_postmaster_start_time()") > started


async def test_recovery_reserves_exact_slot_once_after_compaction(workspace):
    history = await _seed(workspace, "done")
    ticket = await _attest(history, "settled")
    await _tick(workspace, history)
    async with _login("operator") as operator:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await operator.execute("UPDATE test_schema.task_triggers SET enabled=false")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await operator.execute("DELETE FROM test_schema.t105_checkpoint")
        async with operator.transaction(isolation="repeatable_read"):
            assert not await operator.fetchval(RESERVE, ticket)
    async with _login("reviewer") as reviewer:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await reviewer.fetchval(RESERVE, ticket)
    async with _login() as admin, admin.transaction():
        await admin.execute("LOCK TABLE test_schema.task_runs IN ROW EXCLUSIVE MODE")
        assert not await _reserve(ticket)
    async with _login("operator") as operator:
        transaction = operator.transaction()
        await transaction.start()
        assert await operator.fetchval(RESERVE, ticket)
        assert not await _reserve(ticket)
        assert not await operator.fetchval(RESERVE, ticket)
        await transaction.rollback()
    async with _login() as admin:
        assert not await admin.fetchval("SELECT count(*) FROM test_schema.t105_reservation")
    await _restart_if_requested()
    assert await _reserve(ticket)
    assert not await _reserve(ticket)
    await _tick(workspace, history)
    async with _login() as admin:
        assert await admin.fetch("SELECT ticket, trigger_id, occurrence_at FROM test_schema.t105_reservation") == [
            (ticket, history["trigger_id"], D1)
        ]
        assert await admin.fetchval("SELECT count(*) FROM test_schema.t105_settlement") == 1
        assert await admin.fetchrow("SELECT * FROM test_schema.t105_history") == history


async def test_recovery_holds_while_trigger_is_locked_for_arming(workspace):
    history = await _seed(workspace, "done")
    ticket = await _attest(history, "settled")
    async with _login() as scheduler:
        async with scheduler.transaction():
            # Same row lock as TaskTriggerService.configure, before any UPDATE.
            trigger = await scheduler.fetchval(
                "SELECT id FROM test_schema.task_triggers WHERE id=$1 FOR UPDATE", history["trigger_id"]
            )
            assert trigger == history["trigger_id"]
            assert not await _reserve(ticket)
            assert not await scheduler.fetchval("SELECT count(*) FROM test_schema.t105_reservation")
            mutation = scheduler.transaction()
            await mutation.start()
            await scheduler.execute("UPDATE test_schema.task_triggers SET search_from=$1 WHERE id=$2", D0, trigger)
            assert not await _reserve(ticket)
            await mutation.rollback()
        assert await _reserve(ticket)
        assert await scheduler.fetchrow(
            "SELECT ticket, trigger_id, occurrence_at FROM test_schema.t105_reservation"
        ) == (ticket, trigger, D1)


@pytest.mark.parametrize("held", [False, True], ids=["cursor", "hold"])
async def test_recovery_refuses_competing_search_progress(workspace, held):
    history = await _seed(workspace, "done")
    ticket = await _attest(history, "settled")
    await _tick(workspace, history)
    trigger = history["trigger_id"]
    query = "SELECT enabled, next_due_at, search_from, search_hold FROM test_schema.task_triggers WHERE id=$1"
    async with _login() as scheduler:
        checkpoint = await scheduler.fetchrow("SELECT * FROM test_schema.t105_checkpoint")
        async with scheduler.transaction():
            progress = await scheduler.fetchrow(
                """UPDATE test_schema.task_triggers SET search_from=$1,
                    search_hold=CASE WHEN $2 THEN json_build_object(
                        'reason','support','provider','vk','revision',revision,'principal',principal_id) END
                    WHERE id=$3 RETURNING enabled, next_due_at, search_from, search_hold""",
                D0,
                held,
                trigger,
            )
            assert tuple(progress[:3]) == (False, None, D0)
            assert (progress["search_hold"] is not None) == held
            # The broker must refuse even before the new cursor becomes visible.
            assert not await _reserve(ticket)
        assert not await _reserve(ticket)
    await _restart_if_requested()
    assert not await _reserve(ticket)
    async with _login() as admin:
        assert await admin.fetchrow(query, trigger) == progress
        assert await admin.fetchrow("SELECT * FROM test_schema.t105_checkpoint") == checkpoint
        assert not await admin.fetchval("SELECT count(*) FROM test_schema.t105_reservation")


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "collaborator"])
async def test_recovery_requires_original_job_initiator(workspace, missing):
    history = await _seed(workspace, "done")
    ticket = await _attest(history, "settled")
    await _tick(workspace, history)
    async with _login() as admin:
        checkpoint = await admin.fetchrow("SELECT * FROM test_schema.t105_checkpoint")
        initiator = None if missing else workspace.other_user.id
        assert await admin.fetchrow(
            "UPDATE test_schema.jobs SET initiated_by_user_id=$1 WHERE id=$2 RETURNING id, initiated_by_user_id",
            initiator,
            history["job_id"],
        ) == (history["job_id"], initiator)
        assert not await _reserve(ticket)
        assert await admin.fetchrow("SELECT * FROM test_schema.t105_checkpoint") == checkpoint
        assert not await admin.fetchval("SELECT count(*) FROM test_schema.t105_reservation")


async def _insert_batch(db, run_id, status):
    cursor = (
        {"complete": True}
        if status == "complete"
        else {
            "from": D0.isoformat(),
            "target": D1.isoformat(),
            "feeds": {"vk": {"offset": 2}},
            "seen": [],
            "vk": {},
        }
    )
    return await db.fetchrow(
        """INSERT INTO test_schema.task_search_batches
           (run_id, tenant_id, task_id, revision, principal_id, status, snapshot, cursor_encrypted)
           SELECT id, tenant_id, task_id, revision, COALESCE(principal_id, manual_actor_id), $2,
                  json_build_object('scheduled', trigger_id IS NOT NULL), $3
             FROM test_schema.task_runs WHERE id=$1
           RETURNING *""",
        run_id,
        status,
        _encode(cursor),
    )


@pytest.mark.parametrize("status", ["more", "review", "stopped", "complete"])
async def test_recovery_refuses_batch_on_attested_revision(workspace, status):
    history = await _seed(workspace, "done")
    ticket = await _attest(history, "settled")
    await _tick(workspace, history)
    async with _login() as writer:
        checkpoint = await writer.fetchrow("SELECT * FROM test_schema.t105_checkpoint")
        run_id = history["run_id"]
        if status == "stopped":
            # A separate retained manual receipt need not have a surviving Job.
            run_id = await writer.fetchval(
                """SELECT id FROM test_schema.task_runs WHERE tenant_id=$1 AND trigger_id IS NULL
                   AND job_id IS NULL AND status='done' ORDER BY id DESC LIMIT 1""",
                history["tenant_id"],
            )
            assert run_id and run_id != history["run_id"]
        batch = await _insert_batch(writer, run_id, status)
        assert batch["status"] == status and batch["run_id"] == run_id
        assert not await _reserve(ticket)
    if status == "review":
        await _restart_if_requested()
        assert not await _reserve(ticket)
    async with _login() as admin:
        assert await admin.fetchrow("SELECT * FROM test_schema.task_search_batches WHERE run_id=$1", run_id) == batch
        assert await admin.fetchrow("SELECT * FROM test_schema.t105_checkpoint") == checkpoint
        assert not await admin.fetchval("SELECT count(*) FROM test_schema.t105_reservation")


async def test_recovery_fences_batch_writer_until_rollback(workspace):
    history = await _seed(workspace, "done")
    ticket = await _attest(history, "settled")
    await _tick(workspace, history)
    async with _login() as writer:
        transaction = writer.transaction()
        await transaction.start()
        # Test the batch table lock alone before INSERT takes a plan FK lock.
        await writer.execute("LOCK TABLE test_schema.task_search_batches IN ROW EXCLUSIVE MODE")
        assert not await _reserve(ticket)
        await _insert_batch(writer, history["run_id"], "more")
        assert not await _reserve(ticket)
        assert not await writer.fetchval("SELECT count(*) FROM test_schema.t105_reservation")
        await transaction.rollback()
        assert not await writer.fetchval("SELECT count(*) FROM test_schema.task_search_batches")
        assert await _reserve(ticket)
        assert not await _reserve(ticket)
        assert await writer.fetchrow("SELECT ticket, trigger_id, occurrence_at FROM test_schema.t105_reservation") == (
            ticket,
            history["trigger_id"],
            D1,
        )
