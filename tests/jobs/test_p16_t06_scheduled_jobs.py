"""P16-T06 scheduled-job repairs: calendar payload boundary, payer identity,
learn/reflect imports, and truthful error categories. Source-only doubles for
external boundaries; the module under test is always the real source."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.utils.error_kinds import classify_error
from tests.source_import_isolation import load_isolated_source

ROOT = Path(__file__).resolve().parents[2]


def _module(name, **attrs):
    module = ModuleType(name)
    module.__path__ = []
    module.__dict__.update(attrs)
    return module


# --- error kinds -----------------------------------------------------------


def test_permission_errors_are_not_generic_io_errors():
    class CustomPermission(PermissionError):
        pass

    assert classify_error(PermissionError("denied")) == "permission_error"
    assert classify_error(CustomPermission("denied")) == "permission_error"
    assert classify_error(OSError("disk")) == "io_error"
    assert classify_error(FileNotFoundError("missing")) == "io_error"
    assert classify_error(TimeoutError("slow")) == "timeout"
    assert classify_error(ConnectionError("down")) == "connection_error"
    assert classify_error(ValueError("bad")) == "value_error"


# --- dispatcher log labels / payload-key contract --------------------------


def test_calendar_sync_is_a_safe_log_label_and_unknown_stays_bounded():
    from app.jobs.dispatcher import _LOG_JOB_TYPES, DISPATCHER_PAYLOAD_KEYS, _log_job_type

    assert "calendar.sync" in _LOG_JOB_TYPES
    assert _log_job_type("calendar.sync") == "calendar.sync"
    assert _log_job_type("not-a-real-type") == "unknown"
    assert _log_job_type(123) == "unknown"
    assert DISPATCHER_PAYLOAD_KEYS == frozenset(
        {"agent_task_id", "job_id", "attempts", "_prior_result", "_trusted_initiated_by_user_id"}
    )


# --- calendar sync payload boundary ----------------------------------------


class _FakeQuery:
    def where(self, *_args):
        return self

    def order_by(self, *_args):
        return self

    def limit(self, *_args):
        return self


class _FakeColumn:
    def __eq__(self, _other):
        return True

    def in_(self, _other):
        return True

    def is_(self, _other):
        return True


class _FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def scalars(self, _statement):
        return NS(all=lambda: [])

    async def scalar(self, _statement):
        return None


def _calendar_module():
    imports = {
        "sqlalchemy": _module("sqlalchemy", select=lambda *_a, **_k: _FakeQuery()),
        "app.core.database": _module("database", async_session_maker=lambda: _FakeSession()),
        "app.core.permissions": _module("permissions", permission_scope=lambda _user: _FakeSession()),
        "app.core.tenant_context": _module("tenant_context", current_tenant_id=lambda: 5, is_bypass=lambda: False),
        "app.models": _module(
            "models",
            User=NS(id=_FakeColumn()),
            WorkspaceConnection=NS(
                id=_FakeColumn(),
                tenant_id=_FakeColumn(),
                provider_id=_FakeColumn(),
                is_active=_FakeColumn(),
                state=_FakeColumn(),
                owner_user_id=_FakeColumn(),
            ),
        ),
        "app.services.calendar.service": _module(
            "calendar_service",
            PROVIDERS=("fake",),
            calendar_service=NS(sync=AsyncMock(return_value={"state": "ok", "events": 0})),
        ),
        "app.services.planner.tasks": _module("planner_tasks", planner_service=NS(_actor=AsyncMock(return_value=None))),
        "app.types": _module("types", ActionType=NS(UPDATE="update")),
        "app.jobs.dispatcher": _module("dispatcher"),  # only the constant mirror is used
    }
    return load_isolated_source("_p16_t06_calendar", ROOT / "app/jobs/job_handlers/calendar_sync.py", imports)


async def test_calendar_sync_accepts_dispatcher_metadata_only_payload():
    module = _calendar_module()
    dispatcher_payload = {
        "agent_task_id": 11,
        "job_id": 99,
        "attempts": 0,
        "_prior_result": {},
        "_trusted_initiated_by_user_id": None,
    }
    assert await module.handle_calendar_sync(dispatcher_payload) == {"status": "skipped", "runs": []}
    assert await module.handle_calendar_sync({}) == {"status": "skipped", "runs": []}
    assert await module.handle_calendar_sync(None) == {"status": "skipped", "runs": []}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"tenant_id": 9},
        {"connection_id": 1},
        {"agent_task_id": 11, "tenant_id": 9},
        {"_trusted_actor": 7},
    ],
)
async def test_calendar_sync_rejects_caller_payload(payload):
    module = _calendar_module()
    with pytest.raises(ValueError, match="calendar_sync_payload_forbidden"):
        await module.handle_calendar_sync(payload)


def test_calendar_sync_trusted_keys_match_dispatcher_contract():
    from app.jobs.dispatcher import DISPATCHER_PAYLOAD_KEYS

    module = _calendar_module()
    assert module.DISPATCHER_PAYLOAD_KEYS == DISPATCHER_PAYLOAD_KEYS


# --- catalog execution: scheduled payer identity ---------------------------


class _PersonalBillingError(PermissionError):
    pass


class _PersonalBillingUnavailable(RuntimeError):
    pass


def _catalog_execution(resolve_side_effect=None, resolve_return=None, workspace_owner_return=None):
    context = load_isolated_source(
        "_p16_t06_catalog_context",
        ROOT / "app/core/personal_catalog_context.py",
        {"app.core.permissions": _module("permissions", get_current_user=lambda: None)},
    )
    payer = NS(
        resolve_scheduled_task_payer=AsyncMock(side_effect=resolve_side_effect, return_value=resolve_return),
        resolve_scheduled_workspace_owner=AsyncMock(return_value=workspace_owner_return),
    )
    execution = load_isolated_source(
        "_p16_t06_catalog_execution",
        ROOT / "app/services/ai/catalog_execution.py",
        {
            "app.core.personal_catalog_context": context,
            "app.services.billing.payer": _module(
                "payer",
                resolve_scheduled_task_payer=payer.resolve_scheduled_task_payer,
                resolve_scheduled_workspace_owner=payer.resolve_scheduled_workspace_owner,
            ),
            "app.models.managers.personal_billing_manager": _module(
                "personal_billing_manager",
                PersonalBillingUnavailable=_PersonalBillingUnavailable,
                PersonalBillingError=_PersonalBillingError,
            ),
            "app.models": _module(
                "models",
                User=NS(objects=NS(get=AsyncMock(return_value=None))),
                TaskBillingPayer=NS(objects=NS(filter=lambda **_k: NS(first=AsyncMock(return_value=NS())))),
            ),
            "app.models.managers.tenant_manager": _module(
                "tenant_manager",
                tenant_users=NS(web_memberships=AsyncMock(return_value=[])),
            ),
        },
    )
    return execution, context, payer


def _job(job_type, **overrides):
    fields = {"job_type": job_type, "agent_task_id": 42, "tenant_id": 5, "initiated_by_user_id": None}
    fields.update(overrides)
    return NS(**fields)


@pytest.mark.asyncio
async def test_scheduled_learn_runs_under_resolved_payer():
    execution, context, _payer = _catalog_execution(resolve_return=NS(user_id=7))

    async def handler(payload):
        assert context.current_catalog_owner_id() == 7
        return {"status": "ok"}

    assert await execution.run_with_job_catalog(_job("learn"), handler, {}) == {"status": "ok"}


@pytest.mark.asyncio
@pytest.mark.parametrize("job_type", ["learn", "reflect", "analyze"])
async def test_scheduled_job_without_payer_is_intentional_skip(job_type):
    execution, _context, _payer = _catalog_execution(
        resolve_side_effect=PermissionError("An active workspace actor is required")
    )
    called = False

    async def handler(payload):
        nonlocal called
        called = True
        return {"status": "ok"}

    result = await execution.run_with_job_catalog(_job(job_type), handler, {})
    assert result == {"status": "skipped", "reason": "task_payer_unavailable"}
    assert called is False


@pytest.mark.asyncio
async def test_personal_billing_unavailable_is_also_intentional_skip():
    execution, _context, payer = _catalog_execution(
        resolve_side_effect=_PersonalBillingUnavailable("Task payer consent is unavailable"),
        workspace_owner_return=NS(user_id=9),
    )

    async def handler(payload):
        raise AssertionError("handler must not run without a payer")

    result = await execution.run_with_job_catalog(_job("analyze"), handler, {})
    assert result == {"status": "skipped", "reason": "task_payer_unavailable"}
    payer.resolve_scheduled_workspace_owner.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduled_learn_falls_back_to_workspace_owner():
    execution, context, payer = _catalog_execution(
        resolve_side_effect=PermissionError("An active workspace actor is required"),
        workspace_owner_return=NS(user_id=9),
    )

    async def handler(payload):
        assert context.current_catalog_owner_id() == 9
        return {"status": "ok"}

    assert await execution.run_with_job_catalog(_job("learn"), handler, {}) == {"status": "ok"}
    payer.resolve_scheduled_workspace_owner.assert_awaited_once_with(tenant_id=5)


@pytest.mark.asyncio
async def test_invalid_schedule_cannot_fall_back_to_workspace_owner():
    execution, _context, payer = _catalog_execution(
        resolve_side_effect=_PersonalBillingError("retired_schedule_reference"),
        workspace_owner_return=NS(user_id=9),
    )

    async def handler(payload):
        raise AssertionError("an invalid reference must not open the owner's catalog")

    result = await execution.run_with_job_catalog(_job("learn"), handler, {})
    assert result == {"status": "skipped", "reason": "task_payer_unavailable"}
    payer.resolve_scheduled_workspace_owner.assert_not_awaited()


@pytest.mark.asyncio
async def test_stored_initiator_is_never_overridden_by_workspace_owner():
    execution, _context, payer = _catalog_execution(
        resolve_side_effect=PermissionError("An active workspace actor is required"),
        workspace_owner_return=NS(user_id=9),
    )

    async def handler(payload):
        raise AssertionError("handler must not run when the stored initiator failed validation")

    result = await execution.run_with_job_catalog(_job("learn", initiated_by_user_id=8), handler, {})
    assert result == {"status": "skipped", "reason": "task_payer_unavailable"}
    payer.resolve_scheduled_workspace_owner.assert_not_awaited()


@pytest.mark.asyncio
async def test_digest_payer_failure_stays_visible():
    execution, _context, payer = _catalog_execution(
        resolve_side_effect=PermissionError("denied"),
        workspace_owner_return=NS(user_id=9),
    )

    async def handler(payload):
        return {"status": "ok"}

    with pytest.raises(PermissionError):
        await execution.run_with_job_catalog(_job("digest"), handler, {})
    payer.resolve_scheduled_workspace_owner.assert_not_awaited()


@pytest.mark.asyncio
async def test_unrelated_payer_resolution_error_stays_visible():
    execution, _context, _payer = _catalog_execution(resolve_side_effect=RuntimeError("db down"))

    async def handler(payload):
        return {"status": "ok"}

    with pytest.raises(RuntimeError, match="db down"):
        await execution.run_with_job_catalog(_job("learn"), handler, {})


@pytest.mark.asyncio
async def test_taskless_learn_without_initiator_is_intentional_skip():
    execution, _context, _payer = _catalog_execution()

    async def handler(payload):
        raise AssertionError("handler must not run without an initiator")

    job = _job("learn", agent_task_id=None, initiated_by_user_id=None)
    assert await execution.run_with_job_catalog(job, handler, {}) == {
        "status": "skipped",
        "reason": "task_payer_unavailable",
    }


# --- handle_learn / handle_reflect tenant import ---------------------------


class _AwaitableQuery:
    def __init__(self, rows):
        self._rows = rows

    def exclude(self, **_kwargs):
        return self

    def __await__(self):
        async def _coro():
            return list(self._rows)

        return _coro().__await__()


def _handlers_module(memberships):
    @contextmanager
    def _memory_scope(_user_id, _is_owner):
        yield

    async def _run_learn(**_kwargs):
        return {"status": "ok", "llm_cost": 0.5}

    async def _run_reflect(**_kwargs):
        return {"status": "ok", "llm_cost": 0.25}

    tenant_users = NS(filter=lambda **_kwargs: _AwaitableQuery(memberships))
    imports = {
        "app.jobs.source_activity": _module("source_activity", source_in_task_platform_scope=lambda *_a, **_k: True),
        "app.services.monitoring": _module("monitoring", selection=NS()),
        "app.services.social.credentials": _module(
            "credentials", AuthorizationRequired=type("AuthorizationRequired", (Exception,), {})
        ),
        "app.agent.identity": _module("identity", memory_actor_scope=_memory_scope),
        "app.agent.learning": _module("learning", run_learn=_run_learn, run_reflect=_run_reflect),
        "app.core.tenant_context": _module("tenant_context", current_tenant_id=lambda: 5),
        "app.models": _module(
            "models",
            User=NS(objects=NS(get=AsyncMock(side_effect=lambda id, is_active: NS(id=id, is_active=is_active)))),
        ),
        "app.models.managers.tenant_manager": _module("tenant_manager", tenant_users=tenant_users),
    }
    return load_isolated_source("_p16_t06_handlers", ROOT / "app/jobs/handlers.py", imports)


@pytest.mark.asyncio
async def test_handle_learn_and_reflect_use_tenant_context_without_name_error():
    module = _handlers_module([])
    assert await module.handle_learn({}) == {
        "status": "skipped",
        "reason": "no eligible personal chats",
        "actors": 0,
    }
    assert await module.handle_reflect({}) == {
        "status": "skipped",
        "reason": "no eligible personal chats",
        "actors": 0,
    }


@pytest.mark.asyncio
async def test_handle_learn_runs_for_eligible_workspace_owner():
    module = _handlers_module([NS(user_id=7, is_owner=True, ai_chat_enabled=False)])
    result = await module.handle_learn({})
    assert result["status"] == "ok"
    assert result["actors"] == 1
    assert result["llm_cost"] == 0.5
