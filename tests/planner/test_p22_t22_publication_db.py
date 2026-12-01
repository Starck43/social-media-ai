"""Publish and run T22 parameters through the canonical v2 task handlers."""

from copy import deepcopy
from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import func, select

from app.api.v2 import tasks as api
from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.dispatcher import _execute_claimed
from app.models import AgentScenario, WorkspaceConnectionSecret
from app.models.managers.job_manager import JobManager
from app.models.planner.execution_plan import TaskPlanBinding, TaskPlanRevision
from app.models.planner.task_run import TaskRun, TaskTrigger
from app.models.scheduling.agent_task import AgentTask
from app.schemas.work_tasks import PlanDraft, PlanPublication, ScheduleRequest, WorkTaskCreate
from app.services import task_run_operations
from app.services.task_execution_plans import execution_plan_service
from app.services.task_parameters import parse_collection_parameters
from app.utils.crypto import encrypt_secret
from tests.jobs.test_p22_t03_execution_plan_db import _connection
from tests.shared.execution_plan_payloads import mail_plan
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _task_state(task_id, tenant_id):
    task = await api.get_task(task_id)
    async with async_session_maker() as session:
        counts = [
            await session.scalar(select(func.count()).select_from(model).where(model.task_id == task_id))
            for model in (TaskPlanRevision, TaskPlanBinding, TaskTrigger, TaskRun)
        ]
        agent_tasks = await session.scalar(
            select(func.count()).select_from(AgentTask).where(AgentTask.tenant_id == tenant_id)
        )
    return task.version, *counts, agent_tasks


@pytest.mark.parametrize("with_analysis", [False, True], ids=["collection", "optional-scenario"])
async def test_publish_scheduled_social_parameters_on_same_task(workspace, vk_sources, with_analysis):
    require_isolated_schema()
    tenant_id = workspace.tenants[0].id
    own_source, _ = vk_sources
    collection = parse_collection_parameters({"queries": ["synthetic query"], "queries_match": "all"})
    plan = {
        "bindings": [
            {"name": "vk", "capability": "vk.posts.read", "resource_id": own_source, "vk_access": {"mode": "api"}}
        ],
        "steps": [
            {
                "name": "collect",
                "operation": "social.collect",
                "bindings": ["vk"],
                "parameters": {"collection": collection, "window": {"type": "rolling", "days": 3}},
            }
        ],
        "trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "Europe/Kirov"},
        "dry_run": True,
    }
    if with_analysis:
        async with async_session_maker() as session, session.begin():
            scenario = AgentScenario(tenant_id=tenant_id, name="Synthetic", base_prompt="Pinned method")
            session.add(scenario)
            await session.flush()
            scenario_id = scenario.id
        plan["steps"].append(
            {
                "name": "analyze",
                "operation": "social.analyze",
                "inputs": {"posts": ["collect"]},
                "scenario_id": scenario_id,
            }
        )

    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Synthetic social task"))
        before = await _task_state(task.id, tenant_id)
        preview = await api.preview_plan(PlanDraft(plan=plan), task.id)
        assert preview["task_id"] == task.id and preview["runnable"] and preview["scheduled"]
        assert await _task_state(task.id, tenant_id) == before

        invalid = deepcopy(plan)
        invalid["steps"][0]["parameters"]["collection"]["unexpected"] = True
        with pytest.raises(HTTPException) as rejected:
            await api.publish_plan(PlanPublication(plan=invalid, expected_version=task.version), task.id)
        assert rejected.value.status_code == 422
        assert await _task_state(task.id, tenant_id) == before

        published = await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        assert published.task_id == task.id and published.revision == 1
        assert await _task_state(task.id, tenant_id) == (published.task_version, 1, 1, 0, 0, before[-1])
        admitted = await execution_plan_service.load_for_admission(task.id, published.revision)
        assert admitted.plan.steps[0].parameters == plan["steps"][0]["parameters"]
        assert ("Pinned method" in admitted.methodology_json) is with_analysis

        schedule = await api.set_schedule(
            ScheduleRequest(enabled=True, revision=published.revision, expected_version=published.task_version), task.id
        )
        assert schedule.enabled and schedule.timezone_name == "Europe/Kirov"
        assert schedule.task_id == task.id and schedule.revision == published.revision
        before_bad_update = await _task_state(task.id, tenant_id)
        with pytest.raises(HTTPException) as rejected:
            await api.publish_plan(PlanPublication(plan=invalid, expected_version=schedule.task_version), task.id)
        assert rejected.value.status_code == 422
        assert await _task_state(task.id, tenant_id) == before_bad_update

        manual = await api.run_task(task.id, "synthetic-manual")
        assert manual.task_id == task.id and manual.revision == published.revision
        async with async_session_maker() as session:
            trigger = await session.get(TaskTrigger, schedule.trigger_id)
            assert trigger.next_due_at == schedule.next_due_at


async def test_typed_mail_parameters_reach_connector_through_published_run(workspace, monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    connection_id, pin = await _connection(workspace)
    async with async_session_maker() as session, session.begin():
        secret = await session.scalar(
            select(WorkspaceConnectionSecret).where(WorkspaceConnectionSecret.connection_id == connection_id)
        )
        secret.secret_encrypted = encrypt_secret("synthetic-password")
    plan = mail_plan(connection_id, pin)
    plan["steps"].pop()  # T10 owns the Messages sink.
    read = plan["steps"][0]
    read.pop("max_items")
    read.pop("window")
    read["parameters"] = {
        "max_items": 25,
        "window": {"type": "fixed", "start": "2026-03-03", "end": "2026-03-04"},
    }
    provider = MagicMock(return_value=[(42, 1, "sender@example.invalid", "", "S", None, None, None)])
    monkeypatch.setattr(task_run_operations, "_read_folder", provider)

    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Synthetic mail task"))
        published = await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        assert published.task_id == task.id
        receipt = await api.run_task(task.id, "synthetic-mail")
        job = await JobManager.claim_job(receipt.job_id)
        assert job is not None
    outcome = await _execute_claimed(job)
    assert outcome["status"] == "done"
    provider.assert_called_once_with(
        "mailru_mail",
        "synthetic@example.invalid",
        "synthetic-password",
        "INBOX",
        25,
        ("SINCE", "03-Mar-2026", "BEFORE", "05-Mar-2026"),
    )
    with workspace.scope():
        results = await api.list_runs(task.id, 50, None)
        assert results["items"][0].result["steps"]["group"] == {"status": "done", "count": 1}


async def test_publication_requires_executable_operations(workspace):
    require_isolated_schema()
    connection_id, pin = await _connection(workspace)
    plan = mail_plan(connection_id, pin)
    # P22-T10 registered the last contract operation, so preview can no longer
    # report an unimplemented one; an unknown name is refused by the contract
    # before a revision is stored.
    plan["steps"][2]["operation"] = "messages.store_groups_legacy"
    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Synthetic task with unavailable sink"))
        state = await _task_state(task.id, workspace.tenants[0].id)
        with pytest.raises(HTTPException) as refused_preview:
            await api.preview_plan(PlanDraft(plan=plan), task.id)
        assert refused_preview.value.status_code == 422
        with pytest.raises(HTTPException) as refused:
            await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        assert refused.value.status_code == 422
        assert await _task_state(task.id, workspace.tenants[0].id) == state
