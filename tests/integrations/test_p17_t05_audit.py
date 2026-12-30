"""Mocked audit projections and SQL filters; PostgreSQL validation is deferred."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec

import pytest
from sqlalchemy.dialects import postgresql
from starlette.requests import Request

from app.core.tenant_context import tenant_scope
from app.models import ActionAuditEvent
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.services.onec import policy
from app.web.onec_audit import _filters


def request(query):
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": query.encode()})


@pytest.mark.parametrize(
    "query",
    [
        "limit=1001",
        "limit=0",
        "connection_id=-1",
        "actor_id=true",
        "action=crm.contact_create",
        "since=2026-11-01",
        "limit=1&limit=2",
        "password=hidden",
        "before_id=2147483648",
    ],
)
def test_invalid_filters_fail_closed(query):
    with pytest.raises(ValueError):
        _filters(request(query))


def test_actor_filter_is_not_request_identity():
    filters = _filters(request("actor_id=99&connection_id=4&limit=8"))
    assert filters["event_actor_id"] == 99
    assert "actor_id" not in filters
    assert filters["connection_id"] == 4


async def test_manager_filters_before_limit_with_tenant_fenced_join():
    captured = []

    async def execute(statement):
        captured.append(str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

    now = datetime.now(timezone.utc)
    with tenant_scope(7):
        result = await ActionAuditEvent.objects.list_events(
            session=SimpleNamespace(execute=execute),
            since=now - timedelta(days=1),
            until=now,
            onec_only=True,
            connection_id=4,
            actor_id=99,
            before_id=20,
            limit=3,
        )
    assert result == []
    sql = captured[0]
    assert "JOIN" in sql and "business_commands" in sql
    assert "connection_id = 4" in sql and "actor_id = '99'" in sql
    assert "tenant_id = 7" in sql and "resource_kind = 'command'" in sql
    assert "CAST(" in sql and "LIMIT 3" in sql and "onec.command_execute" in sql


@pytest.mark.parametrize("export", [False, True])
async def test_projection_uses_existing_manager_and_export_audit(monkeypatch, export):
    session = object()

    @asynccontextmanager
    async def owned():
        yield session

    event = SimpleNamespace(
        id=1,
        occurred_at=datetime.now(timezone.utc),
        actor_id="99",
        action="onec.command_execute",
        outcome="succeeded",
        resource_kind="command",
        resource_id="3",
        reason_code=None,
        payload="private-data-never-projected",
    )
    authorize = AsyncMock(return_value="admin")
    listing = AsyncMock(return_value=[event])
    recording = AsyncMock()
    monkeypatch.setattr(policy, "authorize_capability", authorize)
    monkeypatch.setattr(ActionAuditEvent.objects, "_get_owned_session", owned)
    monkeypatch.setattr(ActionAuditEvent.objects, "list_events", listing)
    monkeypatch.setattr(ActionAuditEvent.objects, "record_success", recording)
    result = await policy.OneCAuditView().read(
        tenant_id=7,
        actor_id=12,
        event_actor_id=99,
        export=export,
        since=event.occurred_at - timedelta(days=1),
        until=event.occurred_at,
    )
    assert "payload" not in result[0]
    assert listing.call_args.kwargs["actor_id"] == 99
    assert authorize.call_args.kwargs["actor_id"] == 12
    assert recording.await_count == int(export)
    if export:
        assert recording.call_args.kwargs["action"] == "onec.audit_export"
        assert recording.call_args.kwargs["resource_id"] == 7
        assert recording.call_args.kwargs["session"] is session


@pytest.mark.parametrize("export", [False, True])
async def test_missing_audit_grant_does_not_read(monkeypatch, export):
    @asynccontextmanager
    async def owned():
        yield object()

    monkeypatch.setattr(policy, "authorize_capability", AsyncMock(return_value="manager"))
    monkeypatch.setattr(ActionAuditEvent.objects, "_get_owned_session", owned)
    listing = AsyncMock()
    recording = AsyncMock()
    monkeypatch.setattr(ActionAuditEvent.objects, "list_events", listing)
    monkeypatch.setattr(ActionAuditEvent.objects, "record_success", recording)
    with pytest.raises(ConnectionDenied):
        await policy.OneCAuditView().read(tenant_id=7, actor_id=12, export=export)
    listing.assert_not_awaited()
    recording.assert_not_awaited()


@pytest.mark.parametrize("window", ["default", "upper", "explicit"])
async def test_service_supplies_bounded_window_to_real_manager_signature(monkeypatch, window):
    @asynccontextmanager
    async def owned():
        yield object()

    listing = create_autospec(ActionAuditEvent.objects.list_events, return_value=[])
    monkeypatch.setattr(policy, "authorize_capability", AsyncMock(return_value="admin"))
    monkeypatch.setattr(ActionAuditEvent.objects, "_get_owned_session", owned)
    monkeypatch.setattr(ActionAuditEvent.objects, "list_events", listing)
    before = datetime.now(timezone.utc)
    upper = before - timedelta(days=2)
    lower = upper - timedelta(days=7)
    supplied = {} if window == "default" else {"until": upper}
    if window == "explicit":
        supplied["since"] = lower
    assert await policy.OneCAuditView().read(tenant_id=7, actor_id=12, **supplied) == []
    filters = listing.call_args.kwargs
    if window == "default":
        assert before <= filters["until"] <= datetime.now(timezone.utc)
    else:
        assert filters["until"] == upper
    assert filters["since"] == (lower if window == "explicit" else filters["until"] - timedelta(days=30))


def test_migration_checks_match_live_registry():
    import runpy
    from pathlib import Path

    from app.services.audit_codes import audit_check_sql

    migration = runpy.run_path("tests/fixtures/historical/versions/p17t05_onec_audit_export.py")
    policy = runpy.run_path("tests/fixtures/historical/versions/p12t15_folder_policy_audit.py")
    latest = runpy.run_path("tests/fixtures/historical/versions/0178_p22t97_schedule_identity.py")
    assert migration["checks"](export=True) == policy["checks"](policy=False)
    assert policy["checks"](policy=True) == latest["checks"](maintenance=False)
    oauth = runpy.run_path(str(next(Path("migrations/current").glob("*p22_t183_f3_oauth_revoke.py"))))
    assert latest["checks"](maintenance=True) == oauth["checks"](revoke=False)
    assert oauth["checks"](revoke=True) == audit_check_sql()
    assert "onec.audit_export" not in migration["checks"](export=False)["action"]


def test_migration_capability_metadata_matches_runtime():
    import runpy

    from app.core.access_catalog import resource_for, workspace_grants

    migration = runpy.run_path("tests/fixtures/historical/versions/p17t05_onec_audit_export.py")
    for key, model, table, actions in migration["CAPABILITY_RESOURCES"]:
        resource = resource_for(key)
        assert (resource.model_name, resource.table_name) == (model, table)
        assert {action.name for action in resource.actions} == set(actions)
    for role, pairs in migration["CAPABILITY_GRANTS"].items():
        actual = {
            (resource_for(model).key, action.name)
            for model, action in workspace_grants(role)
            if resource_for(model).key.startswith("onec.")
        }
        assert actual == set(pairs)


@pytest.mark.parametrize("present", [False, True])
def test_migration_downgrade_locks_and_preserves_export_evidence(monkeypatch, present):
    import runpy

    from alembic import op
    from sqlalchemy.dialects import postgresql

    statements = []

    def execute(statement, *args):
        statements.append(str(statement))
        return SimpleNamespace(first=lambda: (1,) if present else None)

    bind = SimpleNamespace(execute=execute, dialect=postgresql.dialect())
    monkeypatch.setattr(op, "get_bind", lambda: bind)
    monkeypatch.setattr(op, "drop_constraint", lambda *args, **kwargs: statements.append("drop-check"))
    monkeypatch.setattr(op, "create_check_constraint", lambda *args, **kwargs: statements.append("create-check"))
    migration = runpy.run_path("tests/fixtures/historical/versions/p17t05_onec_audit_export.py")
    if present:
        with pytest.raises(ValueError, match="onec_audit_downgrade_requires_expired_events"):
            migration["downgrade"]()
        assert not any("drop-check" in sql or "DELETE" in sql for sql in statements)
    else:
        migration["downgrade"]()
        assert "drop-check" in statements
        assert any("DELETE" in sql and "model_types" in sql for sql in statements)
    assert "LOCK TABLE" in statements[0] and "ACCESS EXCLUSIVE" in statements[0]
