"""Source pins, ambiguity and taskless staging across schedule retirement."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import delete

from app.core.database import async_session_maker
from app.jobs.handlers import _resolve_content_window, handle_analyze
from app.models import AgentScenario, CollectedItem, LLMCatalog, LLMModel, LLMProvider
from app.models.managers.job_manager import JobManager
from app.models.scheduling.agent_task import agent_task_sources
from app.services.ai.scenario import linked_source_scenario
from tests.shared.legacy_schedules import AgentTask
from tests.shared.maintenance_storage import without_schedules

pytestmark = pytest.mark.tenancy
pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)


@pytest.fixture
async def model_ids(workspace):
    """Use disposable model IDs even on an empty catalog."""
    async with async_session_maker() as db, db.begin():
        catalog = LLMCatalog(kind="personal", owner_user_id=workspace.user.id)
        db.add(catalog)
        await db.flush()
        provider = LLMProvider(
            name="Offline",
            owner_user_id=workspace.user.id,
            uid=uuid4().hex,
            base_url="https://offline.invalid",
            api_format="openai",
            catalog_id=catalog.id,
        )
        db.add(provider)
        await db.flush()
        models = [
            LLMModel(
                owner_user_id=workspace.user.id,
                name=name,
                model_id=name,
                provider_id=provider.id,
                catalog_id=catalog.id,
            )
            for name in ("pinned", "default")
        ]
        db.add_all(models)
        await db.flush()
    try:
        yield tuple(model.id for model in models)
    finally:
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(LLMProvider).where(LLMProvider.id == provider.id))
            await db.execute(delete(LLMCatalog).where(LLMCatalog.id == catalog.id))


async def _scenario(tenant, model=None, *, default=False, active=True):
    async with async_session_maker() as db, db.begin():
        scenario = AgentScenario(
            tenant_id=tenant, name=uuid4().hex, is_default=default, is_active=active, text_llm_model_id=model
        )
        db.add(scenario)
        await db.flush()
        return scenario.id


async def _link(tenant, source, scenario, *, paused=False):
    async with async_session_maker() as db, db.begin():
        task = AgentTask(
            tenant_id=tenant,
            name=uuid4().hex,
            cron_expr="0 * * * *",
            job_type="analyze",
            agent_scenario_id=scenario,
            is_active=not paused,
        )
        db.add(task)
        await db.flush()
        await db.execute(agent_task_sources.insert().values(agent_task_id=task.id, source_id=source))


async def test_only_one_distinct_active_pin_in_this_workspace(workspace, vk_sources, model_ids):
    tenant, foreign = (row.id for row in workspace.tenants)
    source, other = vk_sources
    with workspace.scope():
        assert await linked_source_scenario(source, tenant) is None
        pinned = await _scenario(tenant, model_ids[0])
        await _link(tenant, source, pinned, paused=True)
        assert await linked_source_scenario(True, tenant) is None
        assert await linked_source_scenario(source, 0) is None
        assert (await linked_source_scenario(source, tenant)).text_llm_model_id == model_ids[0]
        await _link(tenant, source, pinned)
        await _link(tenant, source, await _scenario(tenant, active=False))
        await _link(foreign, other, await _scenario(foreign))
        assert await linked_source_scenario(other, tenant) is None
        assert await linked_source_scenario(other, foreign) is None
        assert (await linked_source_scenario(source, tenant)).id == pinned
        await _link(tenant, source, await _scenario(tenant, model_ids[1]))
        assert await linked_source_scenario(source, tenant) is None


async def _analyze(source, expected, model, monkeypatch):
    await CollectedItem.objects.create(
        source_id=source,
        external_id=uuid4().hex,
        content_hash=uuid4().hex,
        platform="vk",
        text="sample",
        media_type="text",
        metrics={},
        author={},
        attachments=[],
    )
    analyze = AsyncMock(return_value=[])
    monkeypatch.setattr("app.services.ai.analyzer.AIAnalyzer", lambda: SimpleNamespace(analyze_content=analyze))
    payload = {"source_ids": [source]}
    job = await JobManager().enqueue("analyze", payload)
    assert await JobManager.claim_job(job.id)
    stats = await handle_analyze({**payload, "job_id": job.id})
    assert stats["sources"] == 1
    analyze.assert_awaited_once()
    assert analyze.await_args.args[1].id == source
    scenario = analyze.await_args.kwargs["agent_scenario"]
    assert (scenario.id, scenario.text_llm_model_id) == (expected, model)


@pytest.mark.parametrize("linked", [False, True])
async def test_taskless_analysis(workspace, vk_sources, model_ids, monkeypatch, linked):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        default = await _scenario(tenant, model_ids[1], default=True)
        pinned = await _scenario(tenant, model_ids[0])
        if linked:
            await _link(tenant, source, pinned)
        await _analyze(source, pinned if linked else default, model_ids[0] if linked else model_ids[1], monkeypatch)


async def test_only_verified_retirement_allows_default(workspace, drill, vk_sources, model_ids, monkeypatch):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        default = await _scenario(tenant, model_ids[1], default=True)
        async with without_schedules(seal=True):
            with pytest.raises(RuntimeError, match="scenario guard missing"):
                await linked_source_scenario(source, tenant)
        async with without_schedules(seal=True, sources=True, scenarios=True):
            await _analyze(source, default, model_ids[1], monkeypatch)
        pinned = await _scenario(tenant, model_ids[0])
        await _link(tenant, source, pinned)
        assert (await linked_source_scenario(source, tenant)).id == pinned


def test_window_priority():
    source = SimpleNamespace(params={"cli_dates": {"start_date": "2026-01-01"}})
    task = {"cli_dates": {"start_date": "2026-01-02"}}
    job = {"cli_dates": {"start_date": "03.01.2026"}}
    assert _resolve_content_window(task, job, source)["start_date"] == date(2026, 1, 3)
    assert _resolve_content_window(task, {}, source)["start_date"] == date(2026, 1, 2)
    assert _resolve_content_window({}, {}, source)["start_date"] == date(2026, 1, 1)
