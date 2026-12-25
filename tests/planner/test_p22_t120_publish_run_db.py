"""P22-T120: combined plan publication and immediate launch on isolated PostgreSQL."""

import asyncio
import json
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from typer.testing import CliRunner

from app.agent.toolset import work_tasks as tools
from app.api.v2 import tasks as api
from app.core.config import settings
from app.core.database import async_session_maker
from app.models import AgentScenario, Job, PersonalBillingAccount
from app.models.planner import Task, TaskPlanBinding, TaskPlanRevision, TaskRun, TaskTrigger
from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
from app.services import task_run_admission
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from cli.commands import work_tasks as cli
from tests.p11_t12_audit_cleanup import purge_tenant_audit_events
from tests.shared.legacy_schedules import AgentTask

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
async def _cleanup_audit(workspace):
    yield
    await purge_tenant_audit_events(workspace.tenants[0].id)


async def _counts(tenant_id: int, task_id: int) -> tuple[int, int, int, int, int, int]:
    async with async_session_maker() as session:
        revisions = await session.scalar(
            select(func.count())
            .select_from(TaskPlanRevision)
            .where(TaskPlanRevision.tenant_id == tenant_id, TaskPlanRevision.task_id == task_id)
        )
        bindings = await session.scalar(
            select(func.count())
            .select_from(TaskPlanBinding)
            .where(TaskPlanBinding.tenant_id == tenant_id, TaskPlanBinding.task_id == task_id)
        )
        runs = await session.scalar(
            select(func.count()).select_from(TaskRun).where(TaskRun.tenant_id == tenant_id, TaskRun.task_id == task_id)
        )
        jobs = await session.scalar(
            select(func.count())
            .select_from(Job)
            .join(TaskRun, Job.task_run_id == TaskRun.id)
            .where(TaskRun.tenant_id == tenant_id, TaskRun.task_id == task_id)
        )
        triggers = await session.scalar(
            select(func.count())
            .select_from(TaskTrigger)
            .where(TaskTrigger.tenant_id == tenant_id, TaskTrigger.task_id == task_id)
        )
        legacy = await session.scalar(
            select(func.count()).select_from(AgentTask).where(AgentTask.tenant_id == tenant_id)
        )
    return revisions, bindings, runs, jobs, triggers, legacy


def _draft(source_id: int, *, limit: int = 20, scenario_id: int | None = None, trigger: dict | None = None) -> dict:
    social = {
        "platforms": ["vk"],
        "source_scope": "selected",
        "source_ids": [source_id],
        "vk_access": {"mode": "api"},
        "window": {"type": "rolling", "days": 7},
        "collection": {"content_types": ["posts"], "limit": limit},
        "trigger": trigger or {"type": "once"},
    }
    if scenario_id is not None:
        social["scenario_id"] = scenario_id
    return {"social_plan": social}


async def _task_state(task_id: int) -> tuple[int, str]:
    async with async_session_maker() as session:
        stored = await session.get(Task, task_id)
        return stored.version, stored.status


async def test_paid_launch_uses_one_confirmed_publication_and_replays_idempotently(workspace, vk_sources, monkeypatch):
    tenant = workspace.tenants[0].id
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    try:
        async with async_session_maker() as session, session.begin():
            scenario = AgentScenario(tenant_id=tenant, name="Synthetic paid analysis", base_prompt="Analyze posts")
            account = PersonalBillingAccount(
                user_id=workspace.user.id,
                is_active=True,
                daily_limit_usd=Decimal("1"),
                configured_at=datetime.now(timezone.utc),
                policy_version="personal-daily-cap-v1",
            )
            session.add_all([scenario, account])
            await session.flush()
            scenario_id = scenario.id

        with workspace.scope():
            card = await tools.work_task_create({"title": "Synthetic paid launch"})
            task_id = card["id"]
            preview = await tools.work_task_preview(task_id, _draft(vk_sources[0], scenario_id=scenario_id))
            assert preview["payer_required"] is True
            assert preview["runnable"] is False
            assert preview["unavailable_reasons"] == ["payer_consent_required"]
            paid_plan = {**preview["execution_plan"], "pay_with_own_account": True}
            paid_preview = await tools.work_task_preview(task_id, paid_plan)
            assert paid_preview["runnable"] is True, paid_preview
            plan = paid_plan
            version = paid_preview["task_version"]

            saved = await tools.work_task_publish(task_id, version, plan, launch_request_key="paid-launch-1")
            assert saved["revision"] == 1
            assert saved["task_version"] == version + 1
            assert saved["run"]["status"] == "pending"
            assert saved["run"]["replayed"] is False
            assert saved["run"]["revision"] == 1
            assert saved["run"]["job_id"] is not None
            assert await _counts(tenant, task_id) == (1, 1, 1, 1, 0, 0)
            assert await _task_state(task_id) == (version + 2, "in_progress")
            async with async_session_maker() as session:
                run = await session.get(TaskRun, saved["run"]["run_id"])
                assert run.payer_user_id == workspace.user.id
                assert run.principal_id == workspace.user.id

            replayed = await tools.work_task_publish(task_id, version, plan, launch_request_key="paid-launch-1")
            assert replayed["revision"] == saved["revision"]
            assert replayed["task_version"] == saved["task_version"]
            assert replayed["run"]["run_id"] == saved["run"]["run_id"]
            assert replayed["run"]["job_id"] == saved["run"]["job_id"]
            assert replayed["run"]["replayed"] is True
            assert await _counts(tenant, task_id) == (1, 1, 1, 1, 0, 0)
            assert await _task_state(task_id) == (version + 2, "in_progress")

            changed_plan = deepcopy(plan)
            changed_plan["social_plan"]["collection"]["limit"] = 10
            with pytest.raises(TaskRunAdmissionError) as conflict:
                await task_run_service.publish_and_admit_manual(
                    task_id,
                    expected_version=version,
                    raw_json=json.dumps(changed_plan),
                    request_key="paid-launch-1",
                )
            assert conflict.value.code == "request_key_conflict"
            with pytest.raises(TaskRunAdmissionError) as version_conflict:
                await task_run_service.publish_and_admit_manual(
                    task_id,
                    expected_version=version + 1,
                    raw_json=json.dumps(plan),
                    request_key="paid-launch-1",
                )
            assert version_conflict.value.code == "request_key_conflict"
            assert await _counts(tenant, task_id) == (1, 1, 1, 1, 0, 0)
    finally:
        async with async_session_maker() as session, session.begin():
            from sqlalchemy import delete

            await session.execute(
                delete(PersonalBillingAccount).where(PersonalBillingAccount.user_id == workspace.user.id)
            )


async def test_combined_publish_rolls_back_publication_when_admission_fails(workspace, vk_sources, monkeypatch):
    tenant = workspace.tenants[0].id

    async def fail_insert(*args, **kwargs):
        raise TaskRunAdmissionError("active_run")

    monkeypatch.setattr(task_run_admission, "_insert_run", fail_insert)
    with workspace.scope():
        card = await tools.work_task_create({"title": "Synthetic rollback"})
        task_id = card["id"]
        preview = await tools.work_task_preview(task_id, _draft(vk_sources[0]))
        assert preview["runnable"] is True
        with pytest.raises(TaskRunAdmissionError) as failed:
            await task_run_service.publish_and_admit_manual(
                task_id,
                expected_version=preview["task_version"],
                raw_json=json.dumps(preview["execution_plan"]),
                request_key="rollback-key",
            )
        assert failed.value.code == "active_run"
        assert await _counts(tenant, task_id) == (0, 0, 0, 0, 0, 0)
        assert await _task_state(task_id) == (card["version"], "todo")
        assert (await tools.work_task_get(task_id))["version"] == card["version"]


async def test_api_and_cli_combined_publish_match_and_publish_only_keeps_schedule_semantics(
    workspace, vk_sources, tmp_path, monkeypatch
):
    tenant = workspace.tenants[0].id
    monkeypatch.setattr(cli, "_SCOPE", {})

    with workspace.scope():
        api_card = await api.create_task(WorkTaskCreate(title="Synthetic API launch"))
        api_preview = await tools.work_task_preview(api_card.id, _draft(vk_sources[0], limit=15))
        api_plan = api_preview["execution_plan"]
        published = await api.publish_plan(
            PlanPublication(
                plan=api_plan,
                expected_version=api_preview["task_version"],
                launch_request_key="api-launch-1",
            ),
            api_card.id,
        )
        assert published.revision == 1 and published.task_version == api_preview["task_version"] + 1
        assert published.run is not None and published.run.status == "pending" and published.run.replayed is False
        assert await _counts(tenant, api_card.id) == (1, 1, 1, 1, 0, 0)

        replay = await api.publish_plan(
            PlanPublication(
                plan=api_plan,
                expected_version=api_preview["task_version"],
                launch_request_key="api-launch-1",
            ),
            api_card.id,
        )
        assert replay.run is not None and replay.run.replayed is True
        assert replay.run.run_id == published.run.run_id and replay.revision == published.revision
        assert await _counts(tenant, api_card.id) == (1, 1, 1, 1, 0, 0)

        changed = deepcopy(api_plan)
        changed["social_plan"]["collection"]["limit"] = 5
        with pytest.raises(HTTPException) as conflict:
            await api.publish_plan(
                PlanPublication(
                    plan=changed,
                    expected_version=api_preview["task_version"],
                    launch_request_key="api-launch-1",
                ),
                api_card.id,
            )
        assert conflict.value.status_code == 409
        with pytest.raises(HTTPException) as invalid:
            await api.publish_plan(
                PlanPublication(
                    plan=api_plan,
                    expected_version=api_preview["task_version"],
                    launch_request_key=" ",
                ),
                api_card.id,
            )
        assert invalid.value.status_code == 422

        cli_card = await tools.work_task_create({"title": "Synthetic CLI launch"})
        cli_preview = await tools.work_task_preview(cli_card["id"], _draft(vk_sources[0], limit=25))
        cli_plan_file = tmp_path / "paid-launch-plan.json"
        cli_plan_file.write_text(json.dumps(cli_preview["execution_plan"]), encoding="utf-8")

    cli_args = [
        "--tenant",
        str(tenant),
        "--user",
        str(workspace.user.id),
        "publish",
        str(cli_card["id"]),
        "--plan",
        str(cli_plan_file),
        "--version",
        str(cli_preview["task_version"]),
        "--launch-request-key",
        "cli-launch-1",
    ]
    first = await asyncio.to_thread(CliRunner().invoke, cli.app, cli_args)
    assert first.exit_code == 0, first.output
    cli_saved = json.loads(first.stdout)
    assert cli_saved["revision"] == 1 and cli_saved["run"]["status"] == "pending"
    assert cli_saved["run"]["replayed"] is False
    assert await _counts(tenant, cli_card["id"]) == (1, 1, 1, 1, 0, 0)
    second = await asyncio.to_thread(CliRunner().invoke, cli.app, cli_args)
    assert second.exit_code == 0, second.output
    cli_replay = json.loads(second.stdout)
    assert cli_replay["run"]["replayed"] is True and cli_replay["run"]["run_id"] == cli_saved["run"]["run_id"]
    assert await _counts(tenant, cli_card["id"]) == (1, 1, 1, 1, 0, 0)

    with workspace.scope():
        publish_only_card = await tools.work_task_create({"title": "Synthetic publish only"})
        publish_only_preview = await tools.work_task_preview(
            publish_only_card["id"],
            _draft(
                vk_sources[0],
                limit=30,
                trigger={"type": "schedule", "cron": "0 9 * * *", "timezone": "Europe/Kirov"},
            ),
        )
        assert publish_only_preview["scheduled"] is True
        publish_only = await tools.work_task_publish(
            publish_only_card["id"],
            publish_only_preview["task_version"],
            publish_only_preview["execution_plan"],
        )
        assert "run" not in publish_only
        assert publish_only["revision"] == 1
        assert await _counts(tenant, publish_only_card["id"]) == (1, 1, 0, 0, 0, 0)
        armed = await tools.work_task_schedule(
            publish_only_card["id"],
            True,
            publish_only["revision"],
            publish_only["task_version"],
        )
        assert armed["enabled"] is True and armed["next_due_at"]
        assert await _counts(tenant, publish_only_card["id"]) == (1, 1, 0, 0, 1, 0)
