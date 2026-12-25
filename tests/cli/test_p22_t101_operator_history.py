"""Installed operator commands on an isolated, disposable schedule store."""

import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select, update
from typer.testing import CliRunner

from app.core.database import async_engine, async_session_maker
from app.models import AgentTask, PlatformRole, User
from app.services.collection.lane_import import KIND_COMMUNITY, ResolvedTarget
from cli.main import app
from tests.shared.legacy_source_links import seed_source_links
from tests.shared.maintenance_storage import observed_schedule_imports, without_schedules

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
    reads = [(tx, sql) for tx, sql in observed if "t12_drill.agent_tasks." in sql or "t12_drill.sources." in sql]
    assert any("t12_drill.agent_task_sources" in sql for _, sql in reads)
    assert not any("agent_tasks.launch_key" in sql or "sources.params" in sql for _, sql in reads)
    assert not any("agent_tasks.last_error" in sql or "agent_tasks.trigger_config" in sql for _, sql in reads)
    if command == "import":
        assert not any("agent_tasks.payload" in sql for _, sql in reads)
    else:
        assert any("agent_tasks.payload ->" in sql for _, sql in reads)
    (guard,) = [tx for tx, sql in observed if "maintenance_legacy_fence" in sql]
    assert guard is not None and all(tx is guard for tx, _ in reads)
