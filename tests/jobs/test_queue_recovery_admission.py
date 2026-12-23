"""NEW actual-source tests, stdlib doubles only; no app/DB/pytest/bootstrap."""

import asyncio
import copy
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests.shared.decomposition_source_loader import load_decomposed_source as load_isolated_source
from tests.shared.job_catalog_double import run_with_job_catalog

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 10, 10, tzinfo=timezone.utc)


def load(name, path, imports=None):
    return load_isolated_source(name, ROOT / path, imports or {})


class Column:
    def __init__(self, name):
        self.name = name

    def __eq__(self, value):
        return self.name, "eq", value

    def __le__(self, value):
        return self.name, "le", value

    def __lt__(self, value):
        return self.name, "lt", value

    def __ge__(self, value):
        return self.name, "ge", value

    def __gt__(self, value):
        return self.name, "gt", value

    def is_(self, value):
        return self.name, "is", value

    def in_(self, values):
        return self.name, "in", values

    def startswith(self, value):
        return self.name, "prefix", value


class Task:
    id = Column("id")
    tenant_id = Column("tenant_id")
    is_active = Column("is_active")
    next_run_at = Column("next_run_at")
    sources = Column("sources")
    agent_scenario = Column("agent_scenario")


class Loader:
    def __init__(self, relationship):
        self.relationships = [relationship]

    def selectinload(self, relationship):
        self.relationships.append(relationship)
        return self


class Source:
    platform = Column("platform")
    id = Column("source_id")
    tenant_id = Column("tenant_id")
    is_active = Column("is_active")
    owner_task_id = Column("owner_task_id")
    lane_private = Column("lane_private")

    @classmethod
    def available_for_task_binding(cls, tenant_id):
        return [
            cls.tenant_id == tenant_id,
            cls.is_active.is_(True),
            cls.owner_task_id.is_(None),
            cls.lane_private.is_(False),
        ]


class Job:
    id = Column("id")
    tenant_id = Column("tenant_id")
    status = Column("status")
    locked_at = Column("locked_at")
    run_at = Column("run_at")
    attempts = Column("attempts")
    max_attempts = Column("max_attempts")
    error = Column("error")
    created_at = Column("created_at")
    initiated_by_user_id = Column("initiated_by_user_id")
    agent_task_id = Column("agent_task_id")


class Query:
    def __init__(self, target):
        self.target = target
        self.criteria = []
        self.skip = None

    def where(self, *criteria):
        for term in criteria:
            self.criteria.extend(term if isinstance(term, list) else [term])
        return self

    def options(self, *options):
        return self

    def with_for_update(self, *, skip_locked):
        self.skip = skip_locked
        return self

    def order_by(self, *criteria):
        return self

    def limit(self, count):
        return self


class Transaction:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        self.before = copy.deepcopy(vars(self.session.fixture.row))
        self.jobs_before = list(self.session.fixture.jobs)
        self.audit_before = list(self.session.fixture.audit_events)

    async def __aexit__(self, kind, error, traceback):
        fixture = self.session.fixture
        try:
            if kind or fixture.commit_error:
                if self.session.locked:
                    vars(fixture.row).clear()
                    vars(fixture.row).update(self.before)
                    fixture.jobs[:] = self.jobs_before
                    fixture.audit_events[:] = self.audit_before
                if not kind:
                    raise fixture.commit_error
            else:
                fixture.commits += 1
        finally:
            if self.session.locked:
                fixture.lock.release()


class Session:
    def __init__(self, fixture):
        self.fixture = fixture
        self.locked = False

    async def __aenter__(self):
        self.fixture.sessions += 1
        return self

    async def __aexit__(self, *args):
        return False

    def begin(self):
        return Transaction(self)

    async def execute(self, query):
        self.fixture.queries.append(query)
        if query.target is Source:
            rows = [
                SimpleNamespace(
                    id=source_id, tenant_id=self.fixture.tenant, is_active=True, params={}, owner_task_id=None
                )
                for source_id in self.fixture.active_sources
            ]
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))
        if query.target is Source.id:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(self.fixture.active_sources)))
        if query.target is Job:
            # Plain (non-locking) read of the task's queued/running occurrence:
            # must not take the fixture lock the admission already holds.
            own = [
                job
                for job in self.fixture.jobs
                if all(
                    (getattr(job, name, None) in value if op == "in" else getattr(job, name, None) == value)
                    for name, op, value in query.criteria
                )
            ]
            own = sorted(own, key=lambda job: job.id)[:1]
            return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: own[0] if own else None))
        if query.skip is True and self.fixture.lock.locked():
            return SimpleNamespace(scalar_one_or_none=lambda: None)
        await self.fixture.lock.acquire()
        self.locked = True
        row = self.fixture.row
        valid = True
        for name, op, value in query.criteria:
            current = getattr(row, name)
            valid = valid and (current <= value if op == "le" else current == value)
        return SimpleNamespace(scalar_one_or_none=lambda: row if valid else None)

    async def flush(self):
        if self.fixture.insert_entered:
            self.fixture.insert_entered.set()
            await self.fixture.insert_release.wait()
        if self.fixture.flush_error:
            raise self.fixture.flush_error

    async def refresh(self, row):
        pass

    # Inert endpoints for the with_db_session double; commit/rollback semantics
    # live in begin()/Transaction above.
    async def commit(self):
        pass

    async def rollback(self):
        pass


def with_db_session_double(factory):
    # Double of app.core.database.with_db_session (the real one is never
    # imported here): explicit non-None session passes through; otherwise the
    # call owns a fake session, commits on success and rolls back + re-raises.
    def with_db_session(func):
        @wraps(func)
        async def wrapper(self, *args, **kwargs):
            if kwargs.get("session") is not None:
                return await func(self, *args, **kwargs)
            async with factory() as session:
                kwargs["session"] = session
                try:
                    result = await func(self, *args, **kwargs)
                    await session.commit()
                    return result
                except Exception:
                    await session.rollback()
                    raise

        return wrapper

    return with_db_session


class Base:
    fixture = None

    def __init__(self, model):
        self.model = model

    @classmethod
    def __class_getitem__(cls, item):
        return cls

    @asynccontextmanager
    async def _get_owned_session(self, session):
        # Admission must pass the caller-owned transaction to enqueue.
        assert session is not None
        yield session

    async def _apply_tenant(self, session, kwargs):
        return kwargs | {"tenant_id": self.fixture.tenant}

    async def create(self, *, session=None, **kwargs):
        self.fixture.create_calls.append((session, kwargs.copy()))
        job = SimpleNamespace(**(kwargs | {"id": 100 + len(self.fixture.jobs), "tenant_id": self.fixture.tenant}))
        self.fixture.jobs.append(job)
        await session.flush()
        return job


def expression(*args):
    return args


SA = SimpleNamespace(
    select=Query,
    and_=expression,
    or_=expression,
    not_=lambda value: ("not", value),
    func=SimpleNamespace(concat=lambda *args: ("concat", *args), coalesce=lambda *args: ("coalesce", *args)),
)
BUDGET = load("app.jobs._closure_budget", "app/jobs/attempt_budget.py", {"sqlalchemy": SA})
POLICY = load("app.jobs._closure_policy", "app/jobs/recovery_policy.py", {"app.jobs.attempt_budget": BUDGET})
CLAIMS = load("_closure_claims", "app/jobs/claim_outcomes.py")
RESULTS = load("_closure_results", "app/jobs/result_outcomes.py")


class ContextError(RuntimeError):
    pass


class SourceJobBusy(RuntimeError):
    def __init__(self, job):
        self.job = job
        super().__init__("source already busy")


class Fixture:
    def __init__(self):
        self.tenant = 31
        self.bypass = False
        self.jobs = []
        self.audit_events = []
        self.queries = []
        self.sessions = 0
        self.commits = 0
        self.lock = asyncio.Lock()
        self.commit_error = None
        self.flush_error = None
        self.insert_entered = None
        self.insert_release = asyncio.Event()
        self.active_sources = set()
        self.create_calls = []
        self.row = SimpleNamespace(
            id=7,
            tenant_id=31,
            is_active=True,
            next_run_at=NOW,
            cron_expr="0 * * * *",
            job_type="learn",
            payload={"original": 1},
            sources=[],
            agent_scenario=None,
            last_run_at=None,
            last_status="failed",
            last_error="old",
            trigger_type=None,
            trigger_config={},
            action_type=None,
            agent_scenario_id=None,
            blacklist=[],
            whitelist=[],
            rate_limit_per_hour=None,
            cooldown_seconds=None,
            dry_run=False,
        )
        context = SimpleNamespace(
            current_tenant_id=lambda: self.tenant, is_bypass=lambda: self.bypass, TenantContextError=ContextError
        )
        config = SimpleNamespace(
            settings=SimpleNamespace(DB_SCHEMA="test_schema", JOB_MAX_ATTEMPTS=3, SCHEDULER_TIMEZONE="UTC")
        )

        class LocalBase(Base):
            pass

        LocalBase.fixture = self

        async def snapshot(session, payload, tenant_id):
            assert session.fixture is self and session.locked and tenant_id == self.tenant
            assert set(payload["source_ids"]) == self.active_sources
            return {**payload, "_telegram_source_grants": {}}

        imports = {
            "app.services.social.telegram_queue_selection": SimpleNamespace(_snapshot_queue_bindings=snapshot),
            "app.models.managers.base_manager": SimpleNamespace(BaseManager=LocalBase),
            **dict.fromkeys(("app.models.scheduling.job",), SimpleNamespace(Job=Job)),
            "app.core.config": config,
            "app.core.tenant_context": context,
            "app.jobs.attempt_budget": BUDGET,
            "app.jobs.recovery_policy": POLICY,
            "sqlalchemy": SA,
        }
        self.job_module = load("app.models.managers._closure_jobs", "app/models/managers/job_manager.py", imports)
        # The scheduler double models a live store. PostgreSQL checks run in the T101 drill.
        self.job_module.require_schedule_storage = AsyncMock()
        self.job_manager = self.job_module.JobManager()
        # Existing task-lock/schedule tests double the new outer workspace gate;
        # actual source-overlap and workspace-lock tests live in test_source_job_admission.py.
        self.job_module.JobManager.lock_source_admission = AsyncMock()
        self.job_module.JobManager._source_activity_context = AsyncMock(return_value=([], {}, set()))
        self.cron_calls = []

        def cron(value, tz, *, after):
            self.cron_calls.append((value, tz, after))
            if value == "invalid":
                raise ValueError("bad cron")
            return after + timedelta(hours=1)

        async def record_success(*, session, **event):
            assert session.fixture is self and session.locked
            assert event["action"] == "scheduling.task_admit"
            assert event["resource_kind"] == "agent_task" and event["resource_id"] == self.row.id
            assert any(job.id == event["job_id"] and job.tenant_id == self.tenant for job in self.jobs)
            self.audit_events.append(event)

        async def required_capabilities(session, payload, *, sources):
            assert session.fixture is self and session.locked
            assert all(source.tenant_id == self.tenant for source in sources)
            return frozenset()

        class EntitlementManager:
            async def evaluate(inner, session, required):
                assert session.fixture is self and session.locked and required == frozenset()
                return SimpleNamespace(allowed=True)

        imports = imports | {
            "app.services.task_plans": SimpleNamespace(
                TaskPlanError=ValueError,
                read_saved_task_plan=lambda _payload: None,
                apply_parsed_task_plan=lambda *_args, **_kwargs: {},
                task_plan_timezone=lambda _payload, fallback: fallback,
            ),
            "app.models.managers.entitlement_manager": SimpleNamespace(EntitlementManager=EntitlementManager),
            "app.services.collection.entitlement_policy": SimpleNamespace(required_capabilities=required_capabilities),
            "app.services.tenancy.entitlements": SimpleNamespace(EntitlementDenied=EntitlementDenied),
            "app.models.audit.action_audit_event": SimpleNamespace(
                ActionAuditEvent=SimpleNamespace(objects=SimpleNamespace(record_success=record_success))
            ),
            "app.services": SimpleNamespace(
                action_audit=SimpleNamespace(
                    log_unknown=lambda **_: None, log_rolled_back=lambda **_: None, log_denied=lambda **_: None
                )
            ),
            "croniter": SimpleNamespace(croniter=lambda *a: None),
            "app.core.permissions": SimpleNamespace(
                require_permission=lambda *a: lambda f: f, get_current_user=lambda: None
            ),
            "app.types": SimpleNamespace(ActionType=SimpleNamespace(CREATE="create", UPDATE="update", DELETE="delete")),
            **dict.fromkeys(
                ("app.models.scheduling.agent_task", "app.models.scheduling.agent_task"),
                SimpleNamespace(AgentTask=Task),
            ),
            **dict.fromkeys(("app.models.collection.source",), SimpleNamespace(Source=Source)),
            "app.jobs.source_activity": SimpleNamespace(
                SOURCE_JOB_TYPES={"collect", "analyze"}, SourceJobBusy=SourceJobBusy
            ),
            "app.models.managers.job_manager": SimpleNamespace(JobManager=self.job_module.JobManager),
            "app.core.database": SimpleNamespace(
                async_session_maker=lambda: Session(self), with_db_session=with_db_session_double(lambda: Session(self))
            ),
            "sqlalchemy.orm": SimpleNamespace(selectinload=Loader),
            "app.tasks.cron": SimpleNamespace(next_run_at=cron),
        }
        imports["app.tasks.schedule_storage"] = load(
            "app.tasks._closure_storage", "app/tasks/schedule_storage.py", {"app.core.config": config}
        )
        self.module = load("app.models.managers._closure_tasks", "app/models/managers/agent_task_manager.py", imports)
        self.manager = self.module.AgentTaskManager()

    async def admit(self, **kwargs):
        return await self.manager._admit_task_run(7, now=NOW, scheduled=True, expected_next_run_at=NOW, **kwargs)


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = Fixture()

    async def test_insert_and_advance_share_session_and_commit(self):
        f = self.fixture
        receipt = await f.admit(timezone_name="Europe/Kirov")
        self.assertEqual(receipt["status"], "enqueued")
        self.assertEqual(len(f.jobs), 1)
        self.assertEqual(f.row.next_run_at, NOW + timedelta(hours=1))
        self.assertEqual(f.row.last_status, "queued")
        self.assertEqual(f.commits, 1)
        self.assertEqual(len(f.audit_events), 1)
        self.assertEqual(f.audit_events[0]["actor_kind"], "scheduler")
        self.assertEqual(f.audit_events[0]["job_id"], f.jobs[0].id)
        self.assertEqual(f.sessions, 1)
        self.assertIsInstance(f.create_calls[0][0], Session)
        f.job_module.require_schedule_storage.assert_awaited_once_with(f.create_calls[0][0])
        self.assertEqual(f.jobs[0].run_at, NOW)
        self.assertEqual(f.jobs[0].agent_task_id, 7)
        self.assertEqual(f.cron_calls, [("0 * * * *", "Europe/Kirov", NOW)])

    async def test_stale_snapshot_cannot_create_second_job(self):
        f = self.fixture
        await f.admit()
        self.assertIsNone(await f.admit())
        self.assertEqual(len(f.jobs), 1)

    async def test_competing_tick_skips_locked_uncommitted_admission(self):
        f = self.fixture
        f.insert_entered = asyncio.Event()
        first = asyncio.create_task(f.admit())
        try:
            await asyncio.wait_for(f.insert_entered.wait(), 1)
            self.assertIsNone(await f.admit())
            f.insert_release.set()
            await first
        finally:
            if not first.done():
                first.cancel()
            await asyncio.gather(first, return_exceptions=True)
        self.assertEqual(len(f.jobs), 1)
        # Every row-locking query must still skip instead of blocking; the
        # scheduled occurrence pre-check is a plain non-locking read.
        self.assertTrue(all(query.skip is True for query in f.queries if query.skip is not None))

    async def test_insert_error_rolls_back_schedule_and_job(self):
        f = self.fixture
        before = copy.deepcopy(vars(f.row))
        f.flush_error = RuntimeError("insert failure")
        with self.assertRaises(RuntimeError):
            await f.admit()
        self.assertEqual(vars(f.row), before)
        self.assertEqual(f.jobs, [])
        self.assertEqual(f.audit_events, [])
        self.assertEqual(f.commits, 0)

    async def test_commit_error_never_returns_receipt_or_second_write(self):
        f = self.fixture
        before = copy.deepcopy(vars(f.row))
        f.commit_error = ConnectionError("ack lost")
        with self.assertRaises(ConnectionError):
            await f.admit()
        self.assertEqual(vars(f.row), before)
        self.assertEqual(f.jobs, [])
        self.assertEqual(f.audit_events, [])
        self.assertEqual(f.sessions, 1)

    async def test_once_insert_disable_and_clear_are_atomic(self):
        f = self.fixture
        f.row.cron_expr = "@once"
        await f.admit()
        self.assertFalse(f.row.is_active)
        self.assertIsNone(f.row.next_run_at)
        self.assertEqual(len(f.jobs), 1)
        self.assertIsNone(await f.admit())

    async def test_inactive_not_due_and_foreign_rows_are_not_admitted(self):
        for changes in ({"is_active": False}, {"next_run_at": NOW + timedelta(seconds=1)}, {"tenant_id": 32}):
            f = Fixture()
            vars(f.row).update(changes)
            self.assertIsNone(await f.admit())
            self.assertEqual(f.jobs, [])

    async def test_missing_malformed_and_bypass_context_fail_before_session(self):
        for tenant, bypass in ((None, False), (True, False), ("31", False), (0, False), (31, True)):
            f = Fixture()
            f.tenant = tenant
            f.bypass = bypass
            with self.assertRaises(ContextError):
                await f.admit()
            self.assertEqual(f.sessions, 0)

    async def test_invalid_timestamp_and_ids_fail_before_session(self):
        f = self.fixture
        for values in (
            {"task_id": True, "now": NOW},
            {"task_id": 7, "now": NOW.replace(tzinfo=None)},
            {"task_id": 7, "now": NOW, "scheduled": True, "expected_next_run_at": None},
        ):
            with self.assertRaises(ValueError):
                await f.manager._admit_task_run(**values)
        self.assertEqual(f.sessions, 0)

    async def test_effective_activity_is_rechecked_under_lock(self):
        for configure in ("inactive_scenario", "no_sources", "inactive_link"):
            f = Fixture()
            f.row.job_type = "collect"
            if configure == "inactive_scenario":
                f.row.agent_scenario = SimpleNamespace(is_active=False)
            if configure == "inactive_link":
                f.row.sources = [SimpleNamespace(is_active=False)]
            self.assertIsNone(await f.admit())
            self.assertEqual(f.jobs, [])

    async def test_workspace_source_fallback_keeps_tenant_predicate(self):
        f = self.fixture
        f.row.job_type = "collect"
        f.active_sources = {14}
        f.row.payload = {"original": 1, "scenario_id": 23}
        receipt = await f.admit()
        self.assertEqual(receipt["status"], "enqueued")
        self.assertIn(("tenant_id", "eq", 31), f.queries[1].criteria)
        self.assertIn(("lane_private", "is", False), f.queries[1].criteria)
        self.assertEqual(receipt["job"].payload["_effective_snapshot"]["scenario_id"], 23)
        self.assertEqual(receipt["job"].payload["_telegram_source_grants"], {})

    async def test_invalid_cron_commits_failure_but_no_job(self):
        f = self.fixture
        f.row.cron_expr = "invalid"
        self.assertEqual((await f.admit())["status"], "invalid_schedule")
        self.assertEqual(f.jobs, [])
        self.assertEqual(f.row.last_status, "failed")
        self.assertEqual(f.row.next_run_at, NOW)

    async def test_manual_recurring_preserves_current_advanced_schedule(self):
        f = self.fixture
        await f.admit()
        advanced = f.row.next_run_at
        receipt = await f.manager._admit_task_run(7, now=NOW)
        self.assertEqual(f.row.next_run_at, advanced)
        self.assertEqual(len(f.jobs), 2)
        self.assertEqual(receipt["job"].payload, {"original": 1})
        self.assertFalse(f.queries[-1].skip)

    async def test_manual_once_disarms_scheduler_in_same_transaction(self):
        f = self.fixture
        f.row.cron_expr = "@once"
        await f.manager._admit_task_run(7, now=NOW)
        self.assertIsNone(await f.admit())
        self.assertEqual(len(f.jobs), 1)

    async def test_actual_cancellation_rolls_back_uncommitted_insert(self):
        f = self.fixture
        before = copy.deepcopy(vars(f.row))
        f.insert_entered = asyncio.Event()
        task = asyncio.create_task(f.admit())
        try:
            await asyncio.wait_for(f.insert_entered.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(vars(f.row), before)
        self.assertEqual(f.jobs, [])

    async def test_actual_runner_counts_only_committed_admissions(self):
        f = self.fixture

        async def get_due(now):
            return [copy.deepcopy(f.row)] if f.row.next_run_at is not None and f.row.next_run_at <= now else []

        f.manager.get_due = get_due
        module = load(
            "app.tasks._closure_runner",
            "app/tasks/runner.py",
            {
                "app.core.config": SimpleNamespace(settings=SimpleNamespace(SCHEDULER_TIMEZONE="UTC")),
                "app.core.tenant_context": SimpleNamespace(
                    tenant_scope=lambda *a, **k: __import__("contextlib").nullcontext()
                ),
                "app.models.managers.agent_task_manager": SimpleNamespace(AgentTaskManager=lambda: f.manager),
                "app.tasks.cron": SimpleNamespace(resolve_tz=lambda *a: "UTC"),
            },
        )
        self.assertEqual(
            await module.tick_tenant(31, now=NOW, tz="Europe/Kirov"), {"due": 1, "enqueued": 1, "failed": 0}
        )
        self.assertEqual(await module.tick_tenant(31, now=NOW), {"due": 0, "enqueued": 0, "failed": 0})
        self.assertEqual(len(f.jobs), 1)

    async def test_actual_manual_wrapper_uses_locked_fresh_task_not_stale_snapshot(self):
        f = self.fixture
        from contextlib import contextmanager

        @contextmanager
        def scope(tenant_id):
            previous = f.tenant
            f.tenant = tenant_id
            try:
                yield
            finally:
                f.tenant = previous

        module = load(
            "_closure_enqueue",
            "tests/shared/legacy_enqueue.py",
            {
                "app.core.tenant_context": SimpleNamespace(tenant_scope=scope),
                "app.models.managers.agent_task_manager": f.module,
            },
        )
        stale = SimpleNamespace(id=7, tenant_id=31, payload={"stale": True}, job_type="prune", cron_expr="@once")
        with self.assertRaisesRegex(ValueError, "Unknown manual fixture flag"):
            await module.enqueue_task_run(stale, {"source_ids": [42]})
        job = await module.enqueue_task_run(stale, {"manual": True})
        self.assertEqual(job.job_type, "learn")
        self.assertEqual(job.payload, {"original": 1, "manual": True})
        self.assertEqual(f.row.payload, {"original": 1})
        self.assertTrue(f.row.is_active)

    async def test_enqueue_optional_session_preserves_default_fields(self):
        f = self.fixture
        f.job_manager.create = AsyncMock(return_value=SimpleNamespace(id=1))
        session = object()
        await f.job_manager.enqueue("learn", run_at=NOW, session=session)
        self.assertIs(f.job_manager.create.await_args.kwargs["session"], session)
        self.assertEqual(f.job_manager.create.await_args.kwargs["max_attempts"], 3)
        await f.job_manager.enqueue("learn", run_at=NOW)
        self.assertNotIn("session", f.job_manager.create.await_args.kwargs)

    async def test_enqueue_uses_actual_session_decorator_without_duplicate_none(self):
        import ast
        from functools import wraps

        source = (ROOT / "app/core/database.py").read_text()
        function = next(
            n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "with_db_session"
        )
        module = ast.Module(body=[function], type_ignores=[])
        namespace = {"wraps": wraps, "Callable": __import__("typing").Callable, "T": object}

        class OwnedSession:
            commit = AsyncMock()
            rollback = AsyncMock()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        owned = OwnedSession()
        namespace["async_session_maker"] = lambda: owned
        exec(compile(module, "actual_database_decorator", "exec"), namespace)
        seen = []

        async def create(manager, *, session, **kwargs):
            seen.append(session)
            return SimpleNamespace(id=1)

        manager = self.fixture.job_manager
        manager.create = namespace["with_db_session"](create).__get__(manager, type(manager))
        await manager.enqueue("learn", run_at=NOW)
        self.assertEqual(seen, [owned])
        owned.commit.assert_awaited_once()
        caller = object()
        await manager.enqueue("learn", run_at=NOW, session=caller)
        self.assertEqual(seen, [owned, caller])
        owned.commit.assert_awaited_once()


# Reaper stop/quarantine policy (no requeue, distinct markers, retained evidence,
# single failing write, same-transaction Task summary) lives in
# tests/test_job_stale_reap.py and tests/test_job_stale_reap_db.py.


class DeliveryFailure(RuntimeError):
    def __init__(self, retryable=False):
        self.retryable = retryable
        super().__init__("known_delivery_failure")


class EntitlementDenied(ValueError):
    pass


class ProgressStopped(RuntimeError):
    pass


class ProgressSession:
    def __init__(self, claim):
        self.claim = claim
        self.lost = False

    async def settle(self):
        pass


class DispatcherPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def run_error(self, error, allow_retry=True):
        job = SimpleNamespace(
            id=11,
            tenant_id=31,
            agent_task_id=None,
            initiated_by_user_id=None,
            job_type="learn",
            status="running",
            attempts=1,
            started_at=NOW,
            payload={},
            result=None,
        )
        jobs = SimpleNamespace(renew_claim=AsyncMock(return_value=True), mark_failed=AsyncMock(), mark_done=AsyncMock())

        async def failed(job_id, *, claim, error, allow_retry, **kwargs):
            return CLAIMS.JobOutcomeReceipt(
                claim, CLAIMS.OutcomeAck.RETRY if allow_retry else CLAIMS.OutcomeAck.FAILED, error=error
            )

        jobs.mark_failed.side_effect = failed
        progress = SimpleNamespace(
            ProgressSession=ProgressSession,
            ProgressStopped=ProgressStopped,
            bind=lambda progress: progress,
            unbind=lambda token: None,
        )
        module = load(
            "_closure_dispatcher",
            "app/jobs/dispatcher.py",
            {
                "app.core.tenant_context": SimpleNamespace(
                    tenant_scope=lambda *a, **k: __import__("contextlib").nullcontext()
                ),
                "app.jobs": SimpleNamespace(progress=progress),
                "app.jobs.claim_outcomes": CLAIMS,
                "app.jobs.result_outcomes": RESULTS,
                "app.jobs.recovery_policy": POLICY,
                "app.jobs.handlers": SimpleNamespace(HANDLERS={}),
                "app.models.managers.job_manager": SimpleNamespace(JobManager=lambda: jobs),
                "app.services.digest.delivery_outcomes": SimpleNamespace(DeliveryFailure=DeliveryFailure),
                "app.services.ai.catalog_execution": SimpleNamespace(run_with_job_catalog=run_with_job_catalog),
                "app.services.tenancy.entitlements": SimpleNamespace(EntitlementDenied=EntitlementDenied),
            },
        )
        module._notify_job_result = AsyncMock()
        handler = AsyncMock(side_effect=error)
        receipt = await module.execute_job(job, handler, allow_retry=allow_retry)
        handler.assert_awaited_once()
        return receipt, jobs, module

    async def test_generic_failure_is_unknown_terminal_without_raw_error(self):
        for error in (ValueError("PRIVATE"), TimeoutError("PRIVATE"), ConnectionError("PRIVATE")):
            receipt, jobs, module = await self.run_error(error)
            self.assertEqual(receipt.acknowledgement, CLAIMS.OutcomeAck.FAILED)
            self.assertFalse(jobs.mark_failed.await_args.kwargs["allow_retry"])
            expected_kind = (
                "value_error"
                if isinstance(error, ValueError)
                else "timeout" if isinstance(error, TimeoutError) else "connection_error"
            )
            self.assertEqual(receipt.error, POLICY.OUTCOME_UNCONFIRMED_PREFIX + expected_kind)
            self.assertNotIn("PRIVATE", str(module._notify_job_result.await_args))
            self.assertIn("не подтверждён", module._notify_job_result.await_args.kwargs["error"])

    async def test_explicit_safe_delivery_retry_preserves_backoff_admission(self):
        receipt, jobs, module = await self.run_error(DeliveryFailure(True))
        self.assertEqual(receipt.acknowledgement, CLAIMS.OutcomeAck.RETRY)
        self.assertTrue(jobs.mark_failed.await_args.kwargs["allow_retry"])
        module._notify_job_result.assert_not_awaited()

    async def test_manual_allow_retry_false_overrides_safe_delivery(self):
        receipt, jobs, module = await self.run_error(DeliveryFailure(True), False)
        self.assertEqual(receipt.acknowledgement, CLAIMS.OutcomeAck.FAILED)

    async def test_truthy_nonboolean_retryable_is_not_safe(self):
        receipt, jobs, module = await self.run_error(DeliveryFailure(1))
        self.assertEqual(receipt.acknowledgement, CLAIMS.OutcomeAck.FAILED)

    async def test_explicit_nonretryable_delivery_error_is_known_not_generic_unknown(self):
        receipt, jobs, module = await self.run_error(DeliveryFailure(False))
        self.assertEqual(receipt.error, "known_delivery_failure")
        self.assertFalse(POLICY.outcome_unconfirmed(receipt.error))


class ProjectionAndRetentionTests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_markers_are_typed_and_include_existing_budget_stop(self):
        for value in (POLICY.OUTCOME_UNCONFIRMED_PREFIX, BUDGET.ATTEMPT_BUDGET_STOP_PREFIX + "old"):
            self.assertTrue(POLICY.outcome_unconfirmed(value))
        for value in (None, 1, {}, "known_delivery_failure"):
            self.assertFalse(POLICY.outcome_unconfirmed(value))

    async def test_ui_shows_unknown_and_does_not_offer_blind_retry(self):
        source = load("_closure_diagnostics", "app/jobs/queue_diagnostics.py", {"app.jobs.recovery_policy": POLICY})
        for failure in (
            POLICY.OUTCOME_UNCONFIRMED_PREFIX + "sensitive",
            BUDGET.ATTEMPT_BUDGET_STOP_PREFIX + "sensitive",
            POLICY.OPERATOR_CANCELLED_ERROR,
        ):
            row = SimpleNamespace(id=1, status="failed", error=failure, result={})
            self.assertTrue(source._job_requires_review(row))
            guidance = source._safe_job_diagnostic(row)
            self.assertEqual(guidance["code"], "outcome_unconfirmed")
            self.assertNotIn("sensitive", repr(guidance))
        # Neither replay nor individual deletion may override this verdict.
        text = (ROOT / "app/templates/sqladmin/_job_controls.html").read_text()
        self.assertIn("panel.actions", text)
        self.assertNotIn("/operate/", text)

    async def test_prune_excludes_both_operational_stop_markers(self):
        class Filter:
            def __init__(self):
                self.calls = []

            def filter(self, *args, **kwargs):
                self.calls.append((args, kwargs))
                return self

            async def delete(self):
                return 0

        query = Filter()
        workspace = AsyncMock(return_value=SimpleNamespace(analysis_retention_days=None, raw_retention_days=None))
        prune_messages = AsyncMock(return_value=0)
        session = SimpleNamespace(begin=lambda: DummyAsyncContext(), close=AsyncMock())
        module = load(
            "_closure_prune",
            "app/jobs/handlers.py",
            {
                "app.core.config": SimpleNamespace(settings=SimpleNamespace(DATA_RETENTION_MONTHS=3)),
                "app.services.monitoring": SimpleNamespace(
                    selection=load("_closure_selection", "app/services/monitoring/selection.py")
                ),
                "app.services.social.credentials": SimpleNamespace(
                    AuthorizationRequired=type("AuthorizationRequired", (Exception,), {})
                ),
                "sqlalchemy": SA,
                "app.core.database": SimpleNamespace(new_session=lambda: session),
                "app.core.tenant_context": SimpleNamespace(current_tenant_id=lambda: 31),
                "app.services.communications.ingest": SimpleNamespace(prune_expired_messages=prune_messages),
                "app.jobs.attempt_budget": BUDGET,
                "app.jobs.recovery_policy": POLICY,
                "app.models": SimpleNamespace(
                    Tenant=SimpleNamespace(objects=SimpleNamespace(get=workspace)),
                    Job=SimpleNamespace(objects=query, created_at=Job.created_at, error=Job.error),
                    CollectedItem=SimpleNamespace(objects=SimpleNamespace(delete_older_than=AsyncMock(return_value=0))),
                    AIAnalytics=SimpleNamespace(objects=SimpleNamespace(delete_expired=AsyncMock(return_value=0))),
                    ActionAuditEvent=SimpleNamespace(objects=SimpleNamespace(delete_expired=AsyncMock(return_value=0))),
                ),
            },
        )
        await module.handle_prune({})
        workspace.assert_awaited_once_with(id=31)
        prune_messages.assert_awaited_once()
        self.assertEqual(prune_messages.await_args.kwargs["tenant_id"], 31)
        self.assertEqual(query.calls, [])  # Job history now uses the independent built-in lifecycle policy.


class DummyAsyncContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class PreparedRunnerSafety(unittest.TestCase):
    def test_owner_runner_guards_before_application_imports(self):
        import ast

        source = (ROOT / "tests/jobs/test_queue_recovery_admission_db.py").read_text()
        tree = ast.parse(source)
        execute = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "execute")
        self.assertIn("--allow-tagged-fixture-commits", source)
        self.assertLess(source.rfind("validate_environment()"), source.rfind("asyncio.run(execute())"))
        self.assertTrue(any(isinstance(node, ast.ImportFrom) and node.module == "app.core" for node in execute.body))
        self.assertNotIn("ensure_test_database", source)
        self.assertNotIn("pg_terminate_backend", source)

    def test_owner_commit_guard_requires_creation_or_verified_cleanup(self):
        source = (ROOT / "tests/jobs/test_queue_recovery_admission_db.py").read_text()
        self.assertIn("phase == 'creation' and inserts", source)
        self.assertIn("connection.info.get('cleanup_verified') is True", source)
        self.assertIn("UPDATE-only or unapproved COMMIT forbidden", source)
        self.assertIn("all(row.slug in {prefix+'-a', prefix+'-b'} and not row.is_active", source)
        self.assertIn("(row.payload or {}).get('synthetic') == prefix", source)

    def runner_guard(self):
        import ast
        import re

        source = (ROOT / "tests/jobs/test_queue_recovery_admission_db.py").read_text()
        execute = next(n for n in ast.parse(source).body if isinstance(n, ast.AsyncFunctionDef) and n.name == "execute")
        nodes = [
            n for n in execute.body if isinstance(n, ast.FunctionDef) and n.name in {"guard_write", "guard_commit"}
        ]
        operators = SimpleNamespace(eq=object(), in_op=object(), and_=object(), or_=object())
        context = {
            "re": re,
            "operators": operators,
            "owned": {"tenants": {31}, "jobs": {7}, "agent_tasks": {5}},
            "prefix": "synthetic",
            "commit_attempts": [],
        }
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "<actual-runner-guards>", "exec"), context)
        return context

    def test_actual_guard_accepts_compiled_and_raw_savepoints_only(self):
        context = self.runner_guard()
        for compiled in (None, SimpleNamespace(statement=SimpleNamespace())):
            for sql in (
                "SAVEPOINT sa_savepoint_1",
                "RELEASE SAVEPOINT sa_savepoint_1",
                "ROLLBACK TO SAVEPOINT sa_savepoint_1",
            ):
                context["guard_write"](
                    SimpleNamespace(info={}), None, sql, {}, SimpleNamespace(compiled=compiled), False
                )
            for sql in ("COMMIT", "DROP TABLE test_schema.jobs", "UPDATE test_schema.jobs SET status=1"):
                with self.assertRaises(RuntimeError):
                    context["guard_write"](
                        SimpleNamespace(info={}), None, sql, {}, SimpleNamespace(compiled=compiled), False
                    )

    def test_actual_guard_rejects_or_escape_and_non_schedule_creation_update(self):
        context = self.runner_guard()
        operators = context["operators"]
        table = SimpleNamespace(name="agent_tasks", schema="test_schema")
        predicate = SimpleNamespace(
            operator=operators.eq,
            left=SimpleNamespace(table=table, name="id"),
            right=SimpleNamespace(key="pk", value=None),
        )
        command = SimpleNamespace(table=table, is_update=True, whereclause=predicate, _values=None)
        compiled = SimpleNamespace(statement=command)
        current = SimpleNamespace(compiled=compiled, compiled_parameters=[{"pk": 5, "last_status": "queued"}])
        connection = SimpleNamespace(info={"fixture_commit_phase": "creation"})
        context["guard_write"](
            connection, None, "UPDATE test_schema.agent_tasks SET last_status=$1 WHERE id=$2", {}, current, False
        )
        with self.assertRaises(RuntimeError):
            context["guard_write"](
                connection, None, "UPDATE test_schema.agent_tasks SET payload=$1 WHERE id=$2", {}, current, False
            )
        command.whereclause = SimpleNamespace(operator=operators.or_, clauses=[predicate, SimpleNamespace()])
        with self.assertRaises(RuntimeError):
            context["guard_write"](
                connection,
                None,
                "UPDATE test_schema.agent_tasks SET last_status=$1 WHERE id=$2 OR true",
                {},
                current,
                False,
            )

    def test_actual_insert_guard_does_not_misclassify_creation_as_schedule_update(self):
        context = self.runner_guard()
        command = SimpleNamespace(table=SimpleNamespace(name="tenants", schema="test_schema"), is_insert=True)
        current = SimpleNamespace(
            compiled=SimpleNamespace(statement=command),
            compiled_parameters=[{"slug": "synthetic-a", "is_active": False}],
        )
        connection = SimpleNamespace(info={"fixture_commit_phase": "creation"})
        context["guard_write"](connection, None, "INSERT INTO test_schema.tenants VALUES ($1)", {}, current, False)
        self.assertEqual(connection.info["fixture_inserts"], {"tenants"})
        self.assertFalse(connection.info.get("fixture_writes"))
        context["guard_commit"](connection)
        self.assertEqual(context["commit_attempts"], [("creation", ["tenants"])])

    def test_actual_schedule_guard_preserves_orm_onupdate_without_timestamp_override(self):
        context = self.runner_guard()
        operators = context["operators"]
        table = SimpleNamespace(name="agent_tasks", schema="test_schema")
        predicate = SimpleNamespace(
            operator=operators.eq,
            left=SimpleNamespace(table=table, name="id"),
            right=SimpleNamespace(key="pk", value=None),
        )
        command = SimpleNamespace(table=table, is_update=True, whereclause=predicate, _values=None)
        current = SimpleNamespace(compiled=SimpleNamespace(statement=command), compiled_parameters=[{"pk": 5}])
        connection = SimpleNamespace(info={"fixture_commit_phase": "creation", "fixture_inserts": {"jobs"}})
        context["guard_write"](
            connection,
            None,
            "UPDATE test_schema.agent_tasks SET last_status=$1, updated_at=now() WHERE id=$2",
            {},
            current,
            False,
        )
        self.assertEqual(connection.info["fixture_writes"], {"agent_tasks"})
        context["guard_commit"](connection)
        for sql in (
            "UPDATE test_schema.agent_tasks SET last_status=$1, updated_at=$2 WHERE id=$3",
            "UPDATE test_schema.agent_tasks SET updated_at=now() WHERE id=$1",
            "UPDATE test_schema.agent_tasks SET payload=$1, updated_at=now() WHERE id=$2",
        ):
            with self.assertRaises(RuntimeError):
                context["guard_write"](connection, None, sql, {}, current, False)

    def test_actual_guard_rejects_negated_owned_predicate_but_allows_parentheses(self):
        context = self.runner_guard()
        operators = context["operators"]
        table = SimpleNamespace(name="jobs", schema="test_schema")
        predicate = SimpleNamespace(
            operator=operators.eq,
            left=SimpleNamespace(table=table, name="id"),
            right=SimpleNamespace(key="pk", value=None),
        )
        command = SimpleNamespace(
            table=table, is_update=True, whereclause=SimpleNamespace(element=predicate, __visit_name__="grouping")
        )
        current = SimpleNamespace(compiled=SimpleNamespace(statement=command), compiled_parameters=[{"pk": 7}])
        connection = SimpleNamespace(info={})
        context["guard_write"](
            connection, None, "UPDATE test_schema.jobs SET status=$1 WHERE (id=$2)", {}, current, False
        )
        command.whereclause = SimpleNamespace(element=predicate, __visit_name__="unary", operator=object())
        with self.assertRaises(RuntimeError):
            context["guard_write"](
                connection, None, "UPDATE test_schema.jobs SET status=$1 WHERE NOT(id=$2)", {}, current, False
            )

    def test_actual_commit_guard_never_counts_driver_ack_or_allows_update_only(self):
        context = self.runner_guard()
        for info in (
            {},
            {"fixture_commit_phase": "creation", "fixture_inserts": set()},
            {"fixture_commit_phase": "cleanup", "cleanup_verified": False},
            {"fixture_commit_phase": "creation", "fixture_inserts": {"tenants"}, "fixture_writes": {"agent_tasks"}},
        ):
            with self.assertRaises(RuntimeError):
                context["guard_commit"](SimpleNamespace(info=info))
        context["guard_commit"](
            SimpleNamespace(
                info={
                    "fixture_commit_phase": "creation",
                    "fixture_inserts": {"jobs"},
                    "fixture_writes": {"agent_tasks"},
                }
            )
        )
        context["guard_commit"](SimpleNamespace(info={"fixture_commit_phase": "cleanup", "cleanup_verified": True}))
        self.assertEqual(len(context["commit_attempts"]), 2)
        source = (ROOT / "tests/jobs/test_queue_recovery_admission_db.py").read_text()
        self.assertLess(source.index("await outer.commit()"), source.index("commits.append((phase, inserted))"))

    def test_distinct_connection_checks_and_uncertainty_limits_are_explicit(self):
        source = (ROOT / "tests/jobs/test_queue_recovery_admission_db.py").read_text()
        self.assertIn("assert a.pid != b.pid", source)
        self.assertIn("state == 'Lock'", source)
        self.assertIn("SELECT 1 / 0", source)
        self.assertIn("UPDATE-only outcome/lease transactions rolled back", source)
        self.assertIn("await outer.rollback()", source)


if __name__ == "__main__":
    unittest.main()
