"""Exercise bounded native dry-run receipts on the actual local queue."""

import asyncio
import json
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from app.agent.toolset.work_tasks import work_task_results, work_task_runs
from app.api.v2 import tasks as api_tasks
from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.claim_outcomes import JobClaimLostError
from app.jobs.dispatcher import _execute_claimed
from app.models import BotAction, CollectedItem, Job, LLMAttempt, LLMOutcomeEvent, TenantUser
from app.models.llm.llm_dispatch_receipt import LLMDispatchReceipt
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.monitoring.collector import ContentCollector
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from app.services.task_run_effect_preview import MAX_EFFECT_PREVIEW_TEXT
from app.web.task_progress import canonical_run_progress
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

FILTER = {"keywords": ["ремонт", "проект"], "mode": "all", "rate_limit_per_hour": 2, "cooldown_seconds": 60}
TEXT_WITH_MATCH = "Ремонт: проект. Synthetic content not in any receipt."


def _raw(source_id, *, preview=True):
    raw = {
        "dry_run": True,
        "bindings": [
            {
                "name": "cached",
                "capability": "vk.posts.read",
                "resource_id": source_id,
                "vk_access": {"mode": "api"},
            }
        ],
        "steps": [{"name": "review", "operation": "social.cached", "bindings": ["cached"], "max_items": 5}],
    }
    if preview:
        raw["effect_preview"] = FILTER
    return json.dumps(raw)


@pytest.fixture
def no_remote(monkeypatch):
    monkeypatch.setattr(settings, "NATIVE_EFFECT_PREVIEW_ENABLED", True)
    forbid = AsyncMock(side_effect=AssertionError("a local preview must never collect from a provider"))
    monkeypatch.setattr(ContentCollector, "collect_from_source", forbid)
    yield
    forbid.assert_not_called()


async def _capture_cache(tenant_ids):
    async with async_session_maker() as session:
        return (
            await session.execute(
                select(
                    CollectedItem.tenant_id,
                    CollectedItem.source_id,
                    CollectedItem.content_hash,
                    CollectedItem.text,
                    CollectedItem.analyze_attempts,
                )
                .where(CollectedItem.tenant_id.in_(tenant_ids))
                .order_by(CollectedItem.id)
            )
        ).all()


async def _seed_cache(workspace, vk_sources):
    ids = [tenant.id for tenant in workspace.tenants]
    contents = ((ids[0], vk_sources[0], TEXT_WITH_MATCH), (ids[0], vk_sources[0], "Ремонт без второго слова"))
    contents += ((ids[1], vk_sources[1], "Ремонт и проект другого пространства"),)
    async with async_session_maker() as session, session.begin():
        for tenant, source, value in contents:
            session.add(
                CollectedItem(
                    tenant_id=tenant,
                    source_id=source,
                    content_hash=sha256(value.encode()).hexdigest(),
                    platform="vk",
                    text=value,
                )
            )
    return await _capture_cache(ids)


async def _publish(workspace, source_id, *, preview=True):
    require_isolated_schema()
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic T99 effect preview"))
        ref = await execution_plan_service.publish(
            task.id, task.version, _raw(source_id, preview=preview), require_runnable=True
        )
        receipt = await task_run_service.admit_manual(
            task.id, expected_revision=ref.revision, request_key="t99-preview"
        )
    return task, ref, receipt


async def _assert_no_effects(tenant_id):
    async with async_session_maker() as session:
        for ledger in (BotAction, LLMAttempt, LLMDispatchReceipt, LLMOutcomeEvent):
            assert (
                await session.scalar(select(func.count()).select_from(ledger).where(ledger.tenant_id == tenant_id)) == 0
            )


async def test_claimed_preview_is_once_scoped_and_never_charged(workspace, vk_sources, no_remote):
    before = await _seed_cache(workspace, vk_sources)
    task, ref, receipt = await _publish(workspace, vk_sources[0])

    contenders = await asyncio.gather(JobManager.claim_job(receipt.job_id), JobManager.claim_job(receipt.job_id))
    jobs = [job for job in contenders if job is not None]
    assert len(jobs) == 1
    outcome = await _execute_claimed(jobs[0])
    assert outcome["status"] == "done"
    with workspace.scope():
        visible = await task_run_service.get_receipt(receipt.run_id)
        replay = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="t99-preview")
    assert replay.replayed and replay.run_id == receipt.run_id and replay.job_id == receipt.job_id
    with workspace.scope(1), pytest.raises(TaskRunAdmissionError, match="run_unavailable"):
        await task_run_service.get_receipt(receipt.run_id)

    expected = {
        "status": "previewed",
        "effect_preview": {
            "scanned": 2,
            "matched": 1,
            "rate_limit_per_hour": 2,
            "cooldown_seconds": 60,
            "guard_state": "not_reserved",
        },
    }
    public = {"coverage": "complete", "steps": {"review": {"status": "previewed"}}}
    assert visible.result == public and replay.result == public
    async with async_session_maker() as session:
        run = await session.get(TaskRun, receipt.run_id)
        job = await session.get(Job, receipt.job_id)
        assert run.result == {"coverage": "complete", "steps": {"review": expected}}
        assert run.payer_user_id is None and run.checkpoint_encrypted is None
        assert job.job_type == "task.execute" and job.agent_task_id is None
        assert "Synthetic content" not in json.dumps(job.result)
        web = canonical_run_progress(run, job)
        assert web["phases"][0]["processed"] is None
        assert "effect_preview" not in json.dumps(web, default=str)
    with workspace.scope():
        api = await api_tasks.list_runs(task.id, limit=50, before_id=None)
        api_serialized = api_tasks.RunReceiptPage.model_validate(api, from_attributes=True).model_dump(mode="json")
        agent = await work_task_runs(task.id, limit=50, before_id=None)
        api_results = await api_tasks.run_results(receipt.run_id)
        agent_results = await work_task_results(receipt.run_id)
    assert api_serialized["items"][0]["result"] == agent["items"][0]["result"] == public
    assert api_results == agent_results == {"run_id": receipt.run_id, "items": [], "sources": []}
    for surface in (api_serialized, agent, web, api_results, agent_results):
        payload = json.dumps(surface, default=str)
        for private in ("effect_preview", "matched", "scanned", "cooldown_seconds", "source_id", "Synthetic content"):
            assert private not in payload
    assert await _capture_cache([tenant.id for tenant in workspace.tenants]) == before
    await _assert_no_effects(workspace.tenants[0].id)


async def test_cancelled_claim_never_records_preview(workspace, vk_sources, no_remote):
    task, _, receipt = await _publish(workspace, vk_sources[0])
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None
    with workspace.scope():
        cancelled = await task_run_service.cancel_run(task.id, receipt.run_id)
    assert cancelled.status == "cancelled"
    with pytest.raises(JobClaimLostError):
        await _execute_claimed(job)
    with workspace.scope():
        final = await task_run_service.get_receipt(receipt.run_id)
    assert final.status == "cancelled" and final.result == {"code": "task_cancelled"}
    await _assert_no_effects(workspace.tenants[0].id)


async def test_preview_rechecks_current_membership_after_admission(workspace, vk_sources, no_remote):
    _, _, receipt = await _publish(workspace, vk_sources[0])
    tenant_id = workspace.tenants[0].id
    async with async_session_maker() as session, session.begin():
        member = await session.scalar(
            select(TenantUser).where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == workspace.user.id)
        )
        member.is_active = False
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None and (await _execute_claimed(job))["status"] == "failed"
    async with async_session_maker() as session:
        run = await session.get(TaskRun, receipt.run_id)
        assert run.status == "failed"
        assert run.result.get("code") == "task_authorization_lost"
        assert not run.result.get("steps") and run.checkpoint_encrypted is None
    await _assert_no_effects(tenant_id)


async def test_master_off_refuses_new_preview_and_keeps_ordinary_dry_run(workspace, vk_sources, no_remote, monkeypatch):
    monkeypatch.setattr(settings, "NATIVE_EFFECT_PREVIEW_ENABLED", False)
    require_isolated_schema()
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic OFF preview"))
        with pytest.raises(ExecutionPlanError, match="unsupported_execution_effects"):
            await execution_plan_service.publish(task.id, task.version, _raw(vk_sources[0]))
        assert await execution_plan_service.get_reference(task.id) is None
    _, _, ordinary = await _publish(workspace, vk_sources[0], preview=False)
    job = await JobManager.claim_job(ordinary.job_id)
    assert job is not None and (await _execute_claimed(job))["status"] == "done"
    with workspace.scope():
        durable = await task_run_service.get_receipt(ordinary.run_id)
    assert durable.result == {"coverage": "complete", "steps": {"review": {"status": "previewed"}}}
    await _assert_no_effects(workspace.tenants[0].id)


async def test_oversize_cache_refuses_preview_without_reporting_match(workspace, vk_sources, no_remote):
    tenant_id = workspace.tenants[0].id
    async with async_session_maker() as session, session.begin():
        session.add(
            CollectedItem(
                tenant_id=tenant_id,
                source_id=vk_sources[0],
                content_hash="a" * 64,
                platform="vk",
                text=("x" * MAX_EFFECT_PREVIEW_TEXT) + "ремонт и проект",
            )
        )
    _, _, receipt = await _publish(workspace, vk_sources[0])
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None and (await _execute_claimed(job))["status"] == "failed"
    async with async_session_maker() as session:
        run = await session.get(TaskRun, receipt.run_id)
        assert run.result["code"] == "task_step_unavailable" and not run.result.get("steps")
        assert run.checkpoint_encrypted is None
    await _assert_no_effects(tenant_id)
