"""Isolated evidence for native rehearsal provenance, not a new history surface."""

import json
import os
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import HTTPException
from sqlalchemy import select, text

from app.agent.toolset.work_tasks import work_task_runs
from app.api.v2 import tasks as api_tasks
from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.claim_outcomes import JobClaim
from app.jobs.dispatcher import _execute_claimed
from app.models import CollectedItem, Job, TenantUser
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskEffectReceipt, TaskRun
from app.services.monitoring.collector import ContentCollector
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_run_effect_claim import DRILL_SCHEMA, synthetic_effect_sink
from app.services.workspace.task_hub import run_history
from tests.shared.legacy_task_creation import seed_legacy_mirror
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

CACHE_TEXT = "history-sentinel synthetic item never exposed in a run projection"


@pytest.fixture(scope="session", autouse=True)
async def private_history_target():
    if os.getenv("P22_T99_HISTORY_DRILL") != "1" or require_isolated_schema() != DRILL_SCHEMA:
        pytest.skip("Requires an explicitly disposable T99 history database")
    assert not settings.NATIVE_EFFECT_REHEARSAL_ENABLED
    async with async_session_maker() as session:
        assert await session.scalar(
            text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''")
        )
        # The isolated rehearsal must have exactly the current migration head.
        config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
        (head,) = ScriptDirectory.from_config(config).get_heads()
        versions = await session.scalars(text("SELECT version_num FROM t99_effect_drill.alembic_version"))
        assert versions.all() == [head]


@pytest.fixture
def sink(monkeypatch):
    monkeypatch.setattr(settings, "NATIVE_EFFECT_REHEARSAL_ENABLED", True)
    external = AsyncMock(side_effect=AssertionError("Must not call a collection provider"))
    monkeypatch.setattr(ContentCollector, "collect_from_source", external)

    async def acknowledge(key):
        return key

    yield AsyncMock(side_effect=acknowledge)
    external.assert_not_called()


async def _stored_effects(tenant_id):
    table = TaskEffectReceipt.__table__
    async with async_session_maker() as session:
        return [
            dict(row)
            for row in (
                await session.execute(select(table).where(table.c.tenant_id == tenant_id).order_by(table.c.id))
            ).mappings()
        ]


async def test_native_receipt_is_exact_and_history_rechecks_membership(sink, workspace, vk_sources):
    tenant_id, actor_id = workspace.tenants[0].id, workspace.user.id
    async with async_session_maker() as session, session.begin():
        session.add(
            CollectedItem(
                tenant_id=tenant_id,
                source_id=vk_sources[0],
                platform="vk",
                content_hash=sha256(CACHE_TEXT.encode()).hexdigest(),
                text=CACHE_TEXT,
            )
        )

    plan = {
        "dry_run": False,
        "bindings": [
            {
                "name": "cached",
                "capability": "vk.posts.read",
                "resource_id": vk_sources[0],
                "vk_access": {"mode": "api"},
            }
        ],
        "steps": [{"name": "one", "operation": "social.cached", "bindings": ["cached"], "max_items": 5}],
        "effect_rehearsal": {"keywords": ["history-sentinel"], "rate_limit_per_hour": 1, "cooldown_seconds": 0},
    }

    with synthetic_effect_sink(sink):
        with workspace.scope():
            task = await task_service.create(CreateTask(title="Isolated native effect history"))
            revision = await execution_plan_service.publish(
                task.id, task.version, json.dumps(plan), require_runnable=True
            )
            first = await task_run_service.admit_manual(
                task.id, expected_revision=revision.revision, request_key="t99-history-first"
            )
        job = await JobManager.claim_job(first.job_id)
        assert job is not None
        claim = JobClaim.capture(job)
        assert (await _execute_claimed(job))["status"] == "done"

        with workspace.scope():
            second = await task_run_service.admit_manual(
                task.id, expected_revision=revision.revision, request_key="t99-history-second"
            )
        assert second.run_id != first.run_id and second.job_id != first.job_id
        refused_job = await JobManager.claim_job(second.job_id)
        assert refused_job is not None
        assert (await _execute_claimed(refused_job))["status"] == "failed"

    records = await _stored_effects(tenant_id)
    assert len(records) == 1
    effect = records[0]
    assert (
        effect["tenant_id"],
        effect["task_id"],
        effect["run_id"],
        effect["revision"],
        effect["principal_id"],
        effect["job_id"],
        effect["claim_attempt"],
        effect["claim_started_at"],
        effect["step_name"],
        effect["state"],
    ) == (
        tenant_id,
        task.id,
        first.run_id,
        revision.revision,
        actor_id,
        first.job_id,
        claim.attempts,
        claim.started_at,
        "one",
        "settled",
    )
    sink.assert_awaited_once_with(effect["effect_key"])

    async with async_session_maker() as session:
        stored_job = await session.get(Job, first.job_id)
        stored_run = await session.get(TaskRun, first.run_id)
        refused_run = await session.get(TaskRun, second.run_id)
        assert stored_job.task_run_id == stored_run.id and stored_job.tenant_id == stored_run.tenant_id == tenant_id
        assert stored_run.job_id == stored_job.id and stored_run.principal_id == actor_id
        assert stored_run.revision == revision.revision and stored_run.payer_user_id is None
        assert refused_run.result["code"] == "effect_rehearsal_rate"

    # Exercise the existing Web history projection, API handler/schema and agent tool;
    # this is not an HTTP middleware or browser test.
    with workspace.scope():
        web = await run_history(task.id)
        api_page = await api_tasks.list_runs(task.id, limit=50, before_id=None)
        api = api_tasks.RunReceiptPage.model_validate(api_page, from_attributes=True).model_dump(mode="json")
        agent = await work_task_runs(task.id, limit=50, before_id=None)

    assert "Достигнут часовой лимит" in web[0]["effect_decision"]
    assert "Лимит в час — 1" in web[0]["effect_decision"]
    assert "Действие смоделировано" in web[1]["effect_decision"]
    expected = [(second.run_id, "failed"), (first.run_id, "done")]
    for history in (web, api["items"], agent["items"]):
        assert [(item["run_id"], item["status"]) for item in history] == expected
    assert agent["items"] == api["items"]
    assert [(row["revision"], row["job_id"]) for row in api["items"]] == [
        (revision.revision, second.job_id),
        (revision.revision, first.job_id),
    ]
    collection = next(phase for phase in web[-1]["phases"] if phase["key"] == "collection")
    assert collection["state"] == "done"
    assert collection["processed"] is None and collection["total"] is None
    private = (
        CACHE_TEXT,
        "history-sentinel",
        "source_id",
        "effect_key",
        "intent_digest",
        "claim_attempt",
        "claim_started_at",
        "cooldown_seconds",
        "rate_limit_per_hour",
        effect["effect_key"],
        effect["intent_digest"],
    )
    for projection in (web, api, agent):
        payload = json.dumps(projection, default=str)
        assert all(term not in payload for term in private)

    # Keep the same original actor, but revoke their membership in the real
    # disposable DB. Each read then opens its own new session and rechecks it.
    async with async_session_maker() as session, session.begin():
        member = await session.scalar(
            select(TenantUser).where(
                TenantUser.tenant_id == tenant_id, TenantUser.user_id == actor_id, TenantUser.channel == "web"
            )
        )
        member.is_active = False
    with workspace.scope():
        with pytest.raises(PermissionError, match="planner_denied"):
            await run_history(task.id)
        with pytest.raises(HTTPException) as denied:
            await api_tasks.list_runs(task.id, limit=50, before_id=None)
        assert denied.value.status_code == 403
        assert await work_task_runs(task.id, limit=50, before_id=None) == {
            "error": "Permission denied",
            "code": "work_task_denied",
        }
    assert await _stored_effects(tenant_id) == records


async def test_mapped_legacy_job_and_action_keep_opaque_identity_on_replay(workspace):
    from datetime import datetime, timezone

    from app.models import BotAction
    from app.models.planner import LegacyTaskId
    from app.services.planner.legacy_migration import AGENT_NAMESPACE, resolve_legacy_task
    from scripts.migrations.schedule_transfer import compatibility_writer
    from tests.shared.legacy_schedules import AgentTask

    tenant = workspace.tenants[0].id
    now = datetime.now(timezone.utc)
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Explicit synthetic owner"))
    async with async_session_maker() as session, session.begin():
        old = AgentTask(
            tenant_id=tenant,
            name="Legacy history",
            cron_expr="0 9 * * *",
            job_type="analyze",
            is_active=False,
            dry_run=True,
        )
        session.add(old)
        await session.flush()
        job = Job(
            tenant_id=tenant,
            agent_task_id=old.id,
            job_type=old.job_type,
            status="done",
            run_at=now,
            finished_at=now,
            initiated_by_user_id=workspace.user.id,
        )
        session.add(job)
        await session.flush()

    proposal = dict(
        idempotency_key="one-history-intent",
        capability="synthetic.history",
        target_ref="opaque",
        payload={},
        origin="task",
        agent_task_id=old.id,
    )
    with workspace.scope():
        action, created = await BotAction.objects.propose(**proposal)
        assert created and action.dry_run

    ref = dict(tenant_id=tenant, namespace=AGENT_NAMESPACE, legacy_id=old.id)
    async with async_session_maker() as session, session.begin():
        assert await resolve_legacy_task(session, **ref) is None
        # An initiator in a historical Job does not prove ownership.
        schedule = await session.get(AgentTask, old.id)
        lookup = select(LegacyTaskId).filter_by(tenant_id=tenant, legacy_namespace=AGENT_NAMESPACE, legacy_id=old.id)
        assert await compatibility_writer.refresh_agent(session, schedule) is None
        assert await session.scalar(lookup) is None
        assert await seed_legacy_mirror(session, schedule, owner_user_id=None) is None
        unresolved = (await session.scalars(lookup)).one()
        assert unresolved.resolution_reason == "owner_unproven" and unresolved.task_id is None
        assert await compatibility_writer.refresh_agent(session, schedule) is None
        await session.refresh(unresolved)
        assert unresolved.resolution == "unresolved" and unresolved.task_id is None
        assert await resolve_legacy_task(session, **ref) is None
        # This fixture separately establishes the owner and an explicit target.
        mapped = await seed_legacy_mirror(session, schedule, owner_user_id=workspace.user.id, attach_to_task_id=task.id)
        assert mapped.id == task.id
    with workspace.scope():
        replay, created = await BotAction.objects.propose(**proposal)
        assert not created and replay.id == action.id and replay.payload_hash == action.payload_hash
    with workspace.scope(1), pytest.raises(PermissionError, match="outside origin workspace"):
        await BotAction.objects.propose(**proposal)
    async with async_session_maker() as session:
        assert (await resolve_legacy_task(session, **ref)).id == task.id
        assert await resolve_legacy_task(session, **{**ref, "tenant_id": workspace.tenants[1].id}) is None
        retained = await session.get(Job, job.id)
        assert retained.agent_task_id == replay.agent_task_id == replay.origin_snapshot["agent_task_id"] == old.id
        assert retained.task_run_id is None and retained.initiated_by_user_id == workspace.user.id
        assert not await session.scalar(select(TaskRun.id).filter_by(tenant_id=tenant, task_id=task.id))
        assert not await session.scalar(select(TaskEffectReceipt.id).filter_by(tenant_id=tenant, task_id=task.id))
