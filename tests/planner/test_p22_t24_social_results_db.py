"""Run canonical cached social reads and authorize their results independently of Messages."""

import pytest
from fastapi import HTTPException

from app.api.v2 import tasks as api
from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.jobs.dispatcher import _execute_claimed
from app.models import CollectedItem
from app.models.managers.job_manager import JobManager
from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
from app.types import ActionType

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_social_coverage_requires_source_access_not_message_access(workspace, vk_sources):
    source_id, _ = vk_sources
    async with async_session_maker() as session, session.begin():
        item = CollectedItem(tenant_id=workspace.tenants[0].id, source_id=source_id, content_hash="synthetic")
        session.add(item)
        await session.flush()
        item_id = item.id

    plan = {
        "bindings": [
            {"name": "vk", "capability": "vk.posts.read", "resource_id": source_id, "vk_access": {"mode": "api"}}
        ],
        "steps": [{"name": "cached", "operation": "social.cached", "bindings": ["vk"]}],
    }
    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Review cached social content"))
        await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        receipt = await api.run_task(task.id, "synthetic-cache")
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None
    outcome = await _execute_claimed(job)
    assert outcome["status"] == "done"

    grants = workspace_grants("owner") - {("unifiedmessage", ActionType.VIEW)}
    with workspace.scope(grants=grants):
        result = await api.run_results(receipt.run_id)
        assert result["items"] == [{"kind": "collected", "id": item_id, "source_id": source_id}]
        assert result["sources"] == [{"source_id": source_id, "count": 1, "status": "done"}]

    with workspace.scope(grants=grants - {("source", ActionType.VIEW)}):
        assert await api.run_results(receipt.run_id) == {"run_id": receipt.run_id, "items": [], "sources": []}

    with workspace.scope(1), pytest.raises(HTTPException) as refused:
        await api.run_results(receipt.run_id)
    assert refused.value.status_code == 404


async def test_paid_social_publication_requires_enabled_personal_billing(workspace, vk_sources, monkeypatch):
    from app.core.config import settings
    from app.models import AgentScenario
    from app.schemas.work_tasks import PlanDraft

    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    async with async_session_maker() as session, session.begin():
        scenario = AgentScenario(tenant_id=workspace.tenants[0].id, name="Synthetic", base_prompt="Analyze")
        session.add(scenario)
        await session.flush()
        scenario_id = scenario.id

    plan = {
        "bindings": [
            {"name": "vk", "capability": "vk.posts.read", "resource_id": vk_sources[0], "vk_access": {"mode": "api"}}
        ],
        "steps": [
            {"name": "cached", "operation": "social.cached", "bindings": ["vk"]},
            {
                "name": "analyze",
                "operation": "social.analyze",
                "inputs": {"posts": ["cached"]},
                "scenario_id": scenario_id,
            },
        ],
        "pay_with_own_account": True,
    }
    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Analyze cached posts"))
        preview = await api.preview_plan(PlanDraft(plan=plan), task.id)
        assert preview["runnable"] is False
        assert preview["unavailable_reasons"] == ["payer_unavailable"]
        with pytest.raises(HTTPException) as refused:
            await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        assert refused.value.status_code == 422
        assert (await api.get_task(task.id)).version == task.version

        published = await api.publish_plan(
            PlanPublication(plan={**plan, "dry_run": True}, expected_version=task.version), task.id
        )
        assert published.task_id == task.id
