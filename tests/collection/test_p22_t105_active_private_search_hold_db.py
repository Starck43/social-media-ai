"""Read-only T105 admission baseline for a genuinely migrated throwaway PostgreSQL."""

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.handlers import _resolve_sources
from app.models import CollectedItem, Job, Platform, Source
from app.models.collection.collection_seen import CollectionSeen
from app.models.planner import (
    LegacyTaskId,
    Task,
    TaskEffectReceipt,
    TaskPlanBinding,
    TaskPlanRevision,
    TaskRun,
    TaskTrigger,
)
from app.models.scheduling.agent_task import agent_task_sources
from app.services.collection.planner import query_source_spec
from app.services.collection.schedule_sources import add_schedule_sources, get_schedule_sources
from app.services.planner.legacy_migration import LegacyMappingConflict
from app.services.social import vk_connections, vk_oauth
from app.services.social.vk_client import VKClient
from app.services.task_creation import prepare_task_plan_create
from app.types import PlatformType, SourceType
from scripts.rehearse_collect_handoff import review, switch
from scripts.rehearse_task_fence import _check_target
from tests.shared.legacy_schedules import AgentTask
from tests.shared.legacy_task_creation import persist_task_create
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

CRON = "0 9 * * *"
DUE = datetime(2035, 1, 3, 9, tzinfo=timezone.utc)
PHRASE = "synthetic custody query"


@pytest.fixture(autouse=True)
async def _isolated_numbered_target():
    # Explicit opt-in and physical cluster proof before any workspace fixture writes.
    if not (root := os.environ.get("T105_APPLICATION_DRILL_ROOT")):
        pytest.skip("dedicated T105 application drill not requested")
    path = Path(root).resolve(strict=True)
    assert path.parent == Path("/tmp").resolve() and path.name.startswith("t105-app-")

    # The disposable cluster owner checks data_directory on this exact socket
    # before writing the manifest. The ordinary pytest role cannot read it.
    manifest = path / "cluster-preflight.json"
    assert manifest.is_file() and not manifest.is_symlink()
    witness = json.loads(manifest.read_text(encoding="utf-8"))
    assert set(witness) == {"data_directory", "cluster_name", "port", "started_at"}
    assert witness["data_directory"] == str(path / "data")
    assert re.fullmatch(r"t105_app_[0-9a-f]{32}", witness["cluster_name"])

    url = make_url(settings.POSTGRES_URL)
    assert url.host is None and url.password is None and url.query.get("host") == str(path / "socket")
    assert url.database == "t105_application_fixture" and url.query.get("port") == witness["port"]
    assert require_isolated_schema() == "t12_drill"
    async with async_session_maker() as db:
        await _check_target(db)
        actual = (
            await db.execute(
                text(
                    "SELECT current_database(), current_setting('cluster_name'), current_setting('port'), "
                    "extract(epoch from pg_postmaster_start_time())::text"
                )
            )
        ).one()
        assert tuple(actual) == (url.database, witness["cluster_name"], witness["port"], witness["started_at"])
        assert (await db.scalars(text("SELECT version_num FROM t12_drill.alembic_version"))).all() == [
            ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
        ]


async def _stage(workspace):
    tenant, foreign_tenant = (row.id for row in workspace.tenants)
    actor = workspace.user.id
    async with async_session_maker() as db, db.begin():
        platform = await db.scalar(select(Platform.id).where(Platform.platform_type == PlatformType.VK))
        schedule = await persist_task_create(
            db,
            task_values={
                "name": "Synthetic owned VK SEARCH",
                "job_type": "collect",
                "cron_expr": CRON,
                "is_active": True,
                "next_run_at": DUE,
            },
            tenant_id=tenant,
        )
        spec = query_source_spec(task_id=schedule.id, platform="vk", query=PHRASE)
        fields = dict(
            platform_id=platform,
            name=spec.name,
            source_type=SourceType.SEARCH,
            owner_user_id=actor,
            params=spec.params,
            is_active=True,
        )
        private = Source(**fields, tenant_id=tenant, external_id=spec.external_id, owner_task_id=schedule.id)
        shared = Source(**fields, tenant_id=tenant, external_id="t105-saved-lookalike")
        foreign = Source(**fields, tenant_id=foreign_tenant, external_id=spec.external_id)
        db.add_all((private, shared, foreign))
        await db.flush()

        prepared = prepare_task_plan_create(
            {},
            {
                "source_scope": "selected",
                "source_ids": [private.id],
                "vk_access": {"mode": "user", "credential_id": 2_000_000_000},
                "trigger": {"type": "schedule", "cron": CRON, "timezone": "UTC"},
            },
            job_type="collect",
        )
        schedule.payload = prepared.payload
        await db.flush()
        assert await get_schedule_sources(schedule.id, session=db) == []
        assert await add_schedule_sources(schedule.id, [private.id], session=db) == 1
        assert await get_schedule_sources(schedule.id, session=db) == [private.id]
        alias = await db.scalar(
            select(LegacyTaskId).filter_by(tenant_id=tenant, legacy_namespace="agent", legacy_id=schedule.id)
        )
        assert alias is not None and alias.resolution == "mapped" and alias.details["source_ids"] == [private.id]
        task = await db.get(Task, alias.task_id)

        # Deliberately inert fixture, not an application publish or a private binding.
        # The current 0188 trigger constraint forbids a due cursor on a disabled target.
        key = dict(tenant_id=tenant, task_id=task.id, revision=1)
        db.add(TaskPlanRevision(**key, scheduled_principal_id=actor, definition_encrypted="inert-disabled-control"))
        await db.flush()
        db.add(TaskTrigger(**key, principal_id=actor, cron_expression=CRON, timezone_name="UTC", enabled=False))
        digest = uuid4().hex * 2
        db.add_all(
            (
                CollectionSeen(
                    tenant_id=tenant, source_id=private.id, external_id="synthetic-post", content_hash=digest
                ),
                CollectedItem(tenant_id=tenant, source_id=private.id, content_hash=digest),
            )
        )
        expected = dict(
            expected_task_id=task.id, expected_version=task.version, expected_fingerprint=alias.source_fingerprint
        )
        return schedule.id, private.id, shared.id, foreign.id, expected


async def _snapshot(tenant_ids, schedule_id):
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        rows = {}
        for model in (
            Source,
            AgentTask,
            LegacyTaskId,
            Task,
            TaskPlanRevision,
            TaskPlanBinding,
            TaskTrigger,
            Job,
            TaskRun,
            TaskEffectReceipt,
            CollectionSeen,
            CollectedItem,
        ):
            table = model.__table__
            result = await db.execute(
                select(table).where(table.c.tenant_id.in_(tenant_ids)).order_by(*table.primary_key.columns)
            )
            rows[model] = tuple(result.mappings())
        rows["links"] = tuple(
            await db.scalars(
                select(agent_task_sources.c.source_id)
                .where(agent_task_sources.c.agent_task_id == schedule_id)
                .order_by(agent_task_sources.c.source_id)
            )
        )
        return rows


async def test_active_private_vk_search_refuses_generic_handoff_without_writes(workspace, monkeypatch):
    access = AsyncMock(side_effect=AssertionError("VK access must not be consulted"))
    oauth = AsyncMock(side_effect=AssertionError("VK OAuth must not be called"))
    request = AsyncMock(side_effect=AssertionError("VK transport must not be called"))
    monkeypatch.setattr(vk_connections, "_authorized_snapshot", access)
    monkeypatch.setattr(vk_oauth, "_post_form", oauth)
    monkeypatch.setattr(VKClient, "_make_request", request)
    tenant_ids = tuple(row.id for row in workspace.tenants)

    with workspace.scope():
        schedule, private, shared, foreign, expected = await _stage(workspace)
        before = await _snapshot(tenant_ids, schedule)
        lane = next(row for row in before[Source] if row["id"] == private)
        assert lane["is_active"] and lane["lane_private"]
        assert lane["owner_task_id"] == schedule and lane["owner_card_id"] is None
        assert before["links"] == (private,)
        assert len(before[AgentTask]) == len(before[TaskTrigger]) == 1
        assert before[AgentTask][0]["is_active"] and before[AgentTask][0]["next_run_at"] == DUE
        assert before[TaskTrigger][0]["task_id"] == expected["expected_task_id"]
        assert not before[TaskTrigger][0]["enabled"] and before[TaskTrigger][0]["next_due_at"] is None
        assert not before[Job] and not before[TaskRun] and not before[TaskEffectReceipt]
        assert before[CollectionSeen][0]["source_id"] == before[CollectedItem][0]["source_id"] == private

        assert [source.id for source in await _resolve_sources(None)] == [shared]
        assert not await _resolve_sources(None, {"source_ids": [private]})
        assert not await _resolve_sources(None, {"source_ids": [private, shared]})
        assert not await _resolve_sources(None, {"source_ids": [foreign]})
        assert await review(schedule, **expected) == {"status": "hold", "reason": "owned_source"}
        assert await _snapshot(tenant_ids, schedule) == before
        with pytest.raises(LegacyMappingConflict, match="^owned_source$"):
            await switch(schedule, **expected)
        assert await _snapshot(tenant_ids, schedule) == before

    with workspace.scope(1):
        assert [source.id for source in await _resolve_sources(None)] == [foreign]
    access.assert_not_called()
    oauth.assert_not_called()
    request.assert_not_called()
