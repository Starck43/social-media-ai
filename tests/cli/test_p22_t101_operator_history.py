"""Installed operator commands on an isolated, disposable schedule store."""

import asyncio
import json
import os
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import IntegrityError
from typer.testing import CliRunner

from app.core.database import async_engine, async_session_maker
from app.core.permissions import operator_permission_scope, permission_scope, platform_request_scope
from app.core.tenant_context import tenant_scope
from app.models import PlatformRole, Source, User
from app.services.collection.lane_import import KIND_COMMUNITY, ResolvedTarget
from app.services.collection.source_deletion import operator_lane_preview
from app.services.task_results import operator_schedule_hint, operator_schedule_list
from app.types import SourceType
from cli.main import app
from tests.shared.legacy_schedules import AgentTask
from tests.shared.legacy_source_links import seed_source_links
from tests.shared.maintenance_storage import (
    committed_contraction,
    observed_schedule_imports,
    observed_sql,
    without_schedules,
)

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def no_live_targets(monkeypatch):
    resolve = AsyncMock(side_effect=AssertionError("Unexpected provider lookup"))
    monkeypatch.setattr("app.services.collection.lane_import.resolve_lane_targets", resolve)
    yield
    resolve.assert_not_awaited()


async def _invoke(*args):
    return await asyncio.to_thread(CliRunner().invoke, app, list(args), terminal_width=160)


@pytest.fixture
async def operator(workspace, drill):
    async with async_session_maker() as db, db.begin():
        admin = await db.scalar(select(PlatformRole.id).filter_by(codename="admin"))
        await db.execute(update(User).filter_by(id=workspace.user.id).values(role_id=admin))
    return ("task", "--operator-user", str(workspace.user.id))


async def _schedules(workspace, sources):
    rows = [
        AgentTask(
            tenant_id=tenant.id,
            name="Same name",
            job_type="collect",
            cron_expr="0 8 * * *",
            next_run_at=datetime(2026, 10, 22, 6, 30, tzinfo=timezone.utc),
            is_active=True,
            last_status="ok",
            last_error="PRIVATE",
            payload={"provider_token": "PRIVATE", "collection": {"limit": 25}},
        )
        for tenant in workspace.tenants
    ]
    async with async_session_maker() as db, db.begin():
        db.add_all(rows)
        await db.flush()
        for task, source in zip(rows, sources, strict=True):
            await seed_source_links(db, task.id, [source])
    return rows


@pytest.mark.parametrize("command", ["list", "pause", "lanes", "import"])
async def test_parked_operator_reads_do_not_resolve_historical_models(operator, workspace, command):
    tenant = workspace.tenants[0]
    async with without_schedules(seal=True):
        await _check_parked(operator, tenant, command)


async def _check_parked(operator, tenant, command):
    with observed_schedule_imports(managers=True) as imports:
        if command == "list":
            result = await _invoke(*operator, "--output", "json", "list")
            assert result.exit_code == 0 and json.loads(result.stdout)["data"] == [], result.exception
        elif command == "pause":
            result = await _invoke(*operator, "pause", "Same name", "--tenant", tenant.slug)
            assert result.exit_code == 3 and "resolve agent" not in result.output
        else:
            options = ("--query", "sample") if command == "lanes" else ("--community", "club101")
            result = await _invoke("collection", command, "71", "--tenant", str(tenant.id), *options)
            assert result.exit_code == 3 and "previews are retired" in result.output, result.exception
    assert not imports


@pytest.mark.parametrize("command", ["lanes", "import"])
async def test_lane_preview_reads_only_scoped_planning_inputs(workspace, drill, vk_sources, monkeypatch, command):
    task, _ = await _schedules(workspace, vk_sources)
    resolver = AsyncMock(return_value=[ResolvedTarget("club101", KIND_COMMUNITY, "-101", -101, None, "Example")])
    monkeypatch.setattr("app.services.collection.lane_import.resolve_lane_targets", resolver)
    options = ("--query", "sample") if command == "lanes" else ("--community", "club101")
    observed = []

    def observe(connection, _cursor, statement, *_args):
        observed.append((connection.get_transaction(), statement))

    engine = async_engine.sync_engine
    event.listen(engine, "before_cursor_execute", observe)
    try:
        result = await _invoke("collection", command, str(task.id), *options)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert result.exit_code == 0 and "nothing was written" in result.output, (result.output, result.exception)
    assert "Same name" in result.output and "PRIVATE" not in result.output
    if command == "import":
        assert f"reuse #{vk_sources[0]}" in result.output
        resolver.assert_awaited_once()
    else:
        assert "sample" in result.output
        resolver.assert_not_awaited()
    reads = [(tx, sql) for tx, sql in observed if "t12_drill.agent_tasks." in sql or "t12_drill.social_sources." in sql]
    assert any("t12_drill.agent_task_sources" in sql for _, sql in reads)
    assert not any("agent_tasks.launch_key" in sql or "sources.params" in sql for _, sql in reads)
    assert not any("agent_tasks.last_error" in sql or "agent_tasks.trigger_config" in sql for _, sql in reads)
    if command == "import":
        assert not any("agent_tasks.payload" in sql for _, sql in reads)
    else:
        assert any("agent_tasks.payload ->" in sql for _, sql in reads)
    (guard,) = [tx for tx, sql in observed if "maintenance_legacy_fence" in sql]
    assert guard is not None and all(tx is guard for tx, _ in reads)


async def test_list_and_retired_hints_use_fresh_operator_and_explicit_tenant(operator, workspace, vk_sources):
    first, second = await _schedules(workspace, vk_sources)
    with observed_sql() as statements:
        result = await _invoke(*operator, "--output", "json", "list")
    assert result.exit_code == 0, (result.output, result.exception)
    assert "PRIVATE" not in result.output
    assert json.loads(result.stdout) == {
        "schema_version": 1,
        "command": "task list",
        "ok": True,
        "exit_code": 0,
        "data": [
            {
                "id": row.id,
                "workspace": tenant.slug,
                "name": row.name,
                "cron": row.cron_expr,
                "job": row.job_type,
                "active": True,
                "next_run_at": row.next_run_at.isoformat(),
                "last_status": "ok",
            }
            for row, tenant in zip((first, second), workspace.tenants, strict=True)
        ],
    }
    (query,) = [s for s in statements if "FROM t12_drill.agent_tasks" in s]
    assert "agent_tasks.payload" not in query and "agent_tasks.last_error" not in query
    assert any("maintenance_legacy_fence" in s for s in statements[: statements.index(query)])
    for command in ("pause", "update", "remove"):
        for row, other, tenant in ((first, second, workspace.tenants[0].slug), (second, first, str(second.tenant_id))):
            with observed_sql() as statements:
                result = await _invoke(*operator, command, row.name, "--tenant", tenant)
            assert result.exit_code == 3 and f"resolve agent {row.id}" in result.output, result.exception
            assert f"resolve agent {other.id}" not in result.output
            (query,) = [s for s in statements if "FROM t12_drill.agent_tasks" in s]
            assert (
                "agent_tasks.tenant_id" in query and "agent_tasks.name" in query and "agent_tasks.payload" not in query
            )
            assert any("maintenance_legacy_fence" in s for s in statements[: statements.index(query)])

    async with async_session_maker() as db, db.begin():
        ordinary = await db.scalar(select(PlatformRole.id).filter_by(codename="user"))
        await db.execute(update(User).filter_by(id=workspace.user.id).values(role_id=ordinary))
    with observed_sql() as statements:
        for args in (("list",), ("pause", first.name, "--tenant", str(first.tenant_id))):
            result = await _invoke(*operator, "--output", "json", *args)
            assert result.exit_code == 4 and json.loads(result.stdout)["error"]["code"] == "operator_required"
    assert not any("t12_drill.agent_tasks" in s or "maintenance_legacy_fence" in s for s in statements)


async def test_operator_readers_deny_bypass_and_interactive_context_before_sql(workspace, drill):
    tenant = workspace.tenants[0].id
    with observed_sql() as statements:
        with tenant_scope(bypass=True):
            with pytest.raises(PermissionError):
                await operator_lane_preview(1, tenant)
            with pytest.raises(PermissionError):
                await operator_schedule_list()
            with operator_permission_scope(), platform_request_scope(), pytest.raises(PermissionError):
                await operator_lane_preview(1, tenant)
            with operator_permission_scope(), permission_scope(workspace.user), pytest.raises(PermissionError):
                await operator_lane_preview(1, tenant)
        with workspace.scope():
            with pytest.raises(PermissionError):
                await operator_schedule_hint("Same name")
            with operator_permission_scope(), pytest.raises(PermissionError):
                await operator_schedule_hint("Same name")
            with operator_permission_scope(), pytest.raises(PermissionError):
                await operator_schedule_list()
            with operator_permission_scope(), pytest.raises(PermissionError):
                await operator_lane_preview(1, tenant)
    assert not statements


@pytest.mark.parametrize("owner", ["own", "card", "orphan", "sibling"])
async def test_preview_rechecks_lane_custody_before_resolution(workspace, drill, vk_sources, owner, monkeypatch):
    from app.services.planner.canonical_tasks import CreateTask, task_service

    task, _ = await _schedules(workspace, vk_sources)
    with workspace.scope():
        card = await task_service.create(CreateTask(title="Held lane")) if owner == "card" else None
        async with async_session_maker() as db, db.begin():
            sibling = AgentTask(tenant_id=task.tenant_id, name="Other", job_type="collect", cron_expr="@once")
            db.add(sibling)
            await db.flush()
            lane = Source(
                tenant_id=task.tenant_id,
                platform_id=(await db.get(Source, vk_sources[0])).platform_id,
                name="Private lane",
                external_id="-303",
                source_type=SourceType.GROUP,
                owner_task_id={"own": task.id, "sibling": sibling.id}.get(owner),
                owner_card_id=card.id if card else None,
                lane_private=True,
                is_active=owner in ("own", "sibling"),
            )
            db.add(lane)
            await db.flush()

        args = ("collection", "import", str(task.id), "--community", "club303", "--tenant", str(task.tenant_id))
        resolve = AsyncMock(return_value=[ResolvedTarget("club303", KIND_COMMUNITY, "-303", -303, None, "Example")])
        monkeypatch.setattr("app.services.collection.lane_import.resolve_lane_targets", resolve)
        candidate = await _invoke(*args)
        assert candidate.exit_code == 0, (candidate.output, candidate.exception)
        assert (f"reuse #{lane.id}" in candidate.output) == (owner == "own")
        if owner != "own":
            assert "skip:" in candidate.output and "Private lane" not in candidate.output
        resolve.assert_awaited_once()
        if owner == "sibling":
            with pytest.raises(IntegrityError, match="Invalid workspace task source binding"):
                async with async_session_maker() as db, db.begin():
                    await seed_source_links(db, task.id, [lane.id])
        async with async_session_maker() as db, db.begin():
            if owner == "sibling":
                # The checked private drill can stage an older, invalid link.
                await db.execute(
                    text("ALTER TABLE t12_drill.agent_task_sources DISABLE TRIGGER guard_task_source_binding")
                )
            await seed_source_links(db, task.id, [lane.id])
            if owner == "sibling":
                await db.execute(
                    text("ALTER TABLE t12_drill.agent_task_sources ENABLE TRIGGER guard_task_source_binding")
                )
        linked = await _invoke(*args)
        if owner == "own":
            assert linked.exit_code == 0 and "Private lane" in linked.output
            assert resolve.await_count == 2
        else:
            assert linked.exit_code == 1 and "not found" in linked.output and "Private lane" not in linked.output
            resolve.assert_awaited_once()


async def test_operator_readers_across_committed_contraction(operator, workspace):
    if not os.environ.get("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires the named disposable contraction clone")
    tenant = workspace.tenants[0]
    async with committed_contraction():
        for command in ("list", "pause", "lanes", "import"):
            await _check_parked(operator, tenant, command)
    result = await _invoke(*operator, "--output", "json", "list")
    assert result.exit_code == 0 and json.loads(result.stdout)["data"] == []


async def test_operator_hint_refuses_out_of_range_workspace_before_sql(operator, workspace):
    actor = await User.objects.prefetch_related("role").get(id=workspace.user.id)
    assert actor.is_platform_admin
    with tenant_scope(2**31), permission_scope(actor), operator_permission_scope(), observed_sql() as queries:
        with pytest.raises(PermissionError, match="concrete workspace"):
            await operator_schedule_hint("Same name")
        assert queries == []


@pytest.mark.parametrize("command", ["list", "pause"])
async def test_operator_does_not_offer_unresolvable_nonpositive_schedule_ids(operator, workspace, command):
    tenant = workspace.tenants[0]
    async with async_session_maker() as db, db.begin():
        db.add(AgentTask(id=-1, tenant_id=tenant.id, name="Invalid", job_type="collect", cron_expr="@once"))
    if command == "list":
        result = await _invoke(*operator, "--output", "json", "list")
        assert result.exit_code == 0 and json.loads(result.stdout)["data"] == []
    else:
        result = await _invoke(*operator, "pause", "Invalid", "--tenant", tenant.slug)
        assert result.exit_code == 3 and "resolve agent" not in result.output
