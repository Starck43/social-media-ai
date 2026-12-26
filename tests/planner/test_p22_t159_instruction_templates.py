"""Instruction template changes are task-local plan revisions."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app.api.v2 import tasks as tasks_v2
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.pii import decrypt_pii, encrypt_pii
from app.core.tenant_context import tenant_scope
from app.models import AgentScenario, Platform, Source, TaskPlanRevision
from app.models.planner import TaskPlanBinding, TaskTrigger
from app.schemas.work_tasks import WorkTaskCreate
from app.services.execution_plan_contracts import Binding, ExecutionPlanError, map_social_plan, parse_execution_plan
from app.services.planner.tasks import PlannerConflict
from app.services.task_execution_plans import _plan_with_instruction_template, execution_plan_service
from app.types import SourceType
from tests.security.test_web_permissions import _client, _drop, _name, _register


def test_instruction_change_preserves_legacy_graph_projection_and_shared_pins():
    binding = Binding(name="vk", capability="vk.posts.read", resource_id=101, vk_access={"mode": "api"})
    social = {
        "version": 2,
        "platforms": ["vk"],
        "source_scope": "selected",
        "source_ids": [101],
        "vk_access": {"mode": "api"},
        "window": {"type": "rolling", "days": 7},
        "scenario_id": 82,
        "pipeline": {"stages": ["collect", "analyze", "digest"]},
        "digest": {"window": {"type": "rolling", "days": 30}, "group_by": "themes", "time_breakdown": True},
    }
    original = map_social_plan({"task_plan": social}, job_type="analyze", bindings=(binding,))

    changed = _plan_with_instruction_template(original, 95)
    assert changed.bindings == original.bindings
    assert changed.steps[0] == original.steps[0]
    assert [step.scenario_id for step in changed.steps] == [None, 95, 95]
    assert changed.social_plan == {**original.social_plan, "scenario_id": 95}

    collect = _plan_with_instruction_template(changed, None)
    assert collect.steps == (original.steps[0],)
    assert collect.bindings == original.bindings
    assert not collect.pay_with_own_account
    assert collect.social_plan == {
        **{key: val for key, val in original.social_plan.items() if key not in {"scenario_id", "pipeline", "digest"}},
        "version": 1,
    }
    reattached = _plan_with_instruction_template(collect, 200)
    assert [step.scenario_id for step in reattached.steps] == [None, 200]
    assert reattached.social_plan["scenario_id"] == 200
    assert reattached.pay_with_own_account

    cached = map_social_plan(
        {"task_plan": {**social, "pipeline": {"stages": ["analyze", "digest"]}}},
        job_type="analyze",
        bindings=(binding,),
    )
    with pytest.raises(ExecutionPlanError, match="instruction_requires_analysis"):
        _plan_with_instruction_template(cached, None)


@pytest.mark.tenancy
@pytest.mark.asyncio
async def test_preview_switch_staleness_disable_and_history(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    owner = tenant_id = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "T159Owner")
            with tenant_scope(tenant_id), permission_scope(owner, member_grants=workspace_grants("owner")):
                first = await AgentScenario.objects.create(
                    tenant_id=tenant_id,
                    name=_name("T159-First"),
                    task_type="social",
                    thinking_effort="medium",
                    content_types=["text"],
                    analysis_types=["sentiment"],
                    base_prompt="Original task prompt",
                    is_active=True,
                )
                second = await AgentScenario.objects.create(
                    tenant_id=tenant_id,
                    name=_name("T159-Second"),
                    task_type="social",
                    thinking_effort="high",
                    content_types=["text", "image"],
                    analysis_types=["topics"],
                    scope={"topics": {"max_topics": 4}},
                    base_prompt="Starting template prompt",
                    summary_prompt="Template summary",
                    media_overrides={"image": "Template image prompt"},
                    max_tokens=2500,
                    is_active=True,
                )
                task = await tasks_v2.create_task(WorkTaskCreate(title="T159 scheduled templated task"))
                platform = await Platform.objects.filter(platform_type="vk").first()
                assert platform is not None
                source = await Source.objects.create(
                    tenant_id=tenant_id,
                    platform_id=platform.id,
                    source_type=SourceType.GROUP,
                    external_id=f"club_{tenant_id}_t159",
                    name="T159 VK source",
                    is_active=True,
                )
                plan = {
                    "bindings": [
                        {
                            "name": "vk",
                            "capability": "vk.posts.read",
                            "resource_id": source.id,
                            "vk_access": {"mode": "api"},
                        }
                    ],
                    "steps": [
                        {"name": "collect", "operation": "social.collect", "bindings": ["vk"], "max_items": 17},
                    ],
                    "trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "UTC"},
                    "dry_run": True,
                }
                original = parse_execution_plan(json.dumps(plan))
                due_at = datetime.now(timezone.utc) + timedelta(hours=2)
                async with async_session_maker() as session, session.begin():
                    session.add(
                        TaskPlanRevision(
                            tenant_id=tenant_id,
                            task_id=task.id,
                            revision=1,
                            scheduled_principal_id=owner.id,
                            definition_encrypted=encrypt_pii(
                                json.dumps({"plan": plan, "methodology": {"renderer_version": 1, "scenarios": {}}})
                            ),
                        )
                    )
                    await session.flush()
                    session.add(
                        TaskPlanBinding(
                            tenant_id=tenant_id,
                            task_id=task.id,
                            revision=1,
                            name="vk",
                            kind="social_source",
                            source_id=source.id,
                        )
                    )
                    session.add(
                        TaskTrigger(
                            tenant_id=tenant_id,
                            task_id=task.id,
                            revision=1,
                            principal_id=owner.id,
                            cron_expression="0 9 * * *",
                            timezone_name="UTC",
                            enabled=True,
                            next_due_at=due_at,
                        )
                    )

                initial = await execution_plan_service.preview_instruction_template(task.id, scenario_id=first.id)
                assert (initial["task_version"], initial["revision"]) == (task.version, 1)
                assert initial["methodology"]["base_prompt"] == "Original task prompt"
                fragment = await client.get(f"/web/tasks/{task.id}/instruction-template?scenario_id={first.id}")
                assert fragment.status_code == 200 and "Original task prompt" in fragment.text
                assert initial["template_signature"] in fragment.text
                assert "no-store" in fragment.headers["cache-control"]
                before = await execution_plan_service.get_reference(task.id)
                assert before.revision == 1
                attached = await execution_plan_service.apply_instruction_template(
                    task.id,
                    scenario_id=first.id,
                    expected_version=initial["task_version"],
                    expected_template_signature=initial["template_signature"],
                )
                assert attached["revision"] == 2

                previous = await execution_plan_service.preview_instruction_template(task.id, scenario_id=second.id)
                await AgentScenario.objects.update_by_id(second.id, base_prompt="Updated template prompt")
                with pytest.raises(PlannerConflict, match="instruction_template_changed"):
                    await execution_plan_service.apply_instruction_template(
                        task.id,
                        scenario_id=second.id,
                        expected_version=previous["task_version"],
                        expected_template_signature=previous["template_signature"],
                    )
                fresh = await execution_plan_service.preview_instruction_template(task.id, scenario_id=second.id)
                assert fresh["revision"] == 2
                assert fresh["methodology"]["base_prompt"] == "Updated template prompt"
                with pytest.raises(PlannerConflict, match="planner_not_editable"):
                    await execution_plan_service.apply_instruction_template(
                        task.id,
                        scenario_id=second.id,
                        expected_version=initial["task_version"],
                        expected_template_signature=fresh["template_signature"],
                    )
                switched = await execution_plan_service.apply_instruction_template(
                    task.id,
                    scenario_id=second.id,
                    expected_version=fresh["task_version"],
                    expected_template_signature=fresh["template_signature"],
                )
                assert switched["revision"] == 3 and not switched["is_task_override"]
                clear = await execution_plan_service.preview_instruction_template(task.id, scenario_id=None)
                assert clear["methodology"] is None and clear["template_signature"] is None
                detached = await execution_plan_service.apply_instruction_template(
                    task.id,
                    scenario_id=None,
                    expected_version=clear["task_version"],
                    expected_template_signature=None,
                )
                assert detached["revision"] == 4

                async with async_session_maker() as session:
                    rows = (
                        await session.scalars(
                            select(TaskPlanRevision)
                            .where(TaskPlanRevision.task_id == task.id)
                            .order_by(TaskPlanRevision.revision)
                        )
                    ).all()
                    history = [json.loads(decrypt_pii(row.definition_encrypted)) for row in rows]
                    trigger = await session.scalar(select(TaskTrigger).where(TaskTrigger.task_id == task.id))
                    bindings = (
                        await session.scalars(
                            select(TaskPlanBinding)
                            .where(TaskPlanBinding.task_id == task.id)
                            .order_by(TaskPlanBinding.revision)
                        )
                    ).all()
                    assert [(row.revision, row.source_id) for row in bindings] == [
                        (revision, source.id) for revision in range(1, 5)
                    ]
                    assert (trigger.revision, trigger.next_due_at, trigger.principal_id) == (4, due_at, owner.id)
                assert all(row.scheduled_principal_id == owner.id for row in rows)
                assert history[1]["methodology"]["scenarios"][str(first.id)]["base_prompt"] == "Original task prompt"
                assert history[2]["methodology"]["scenarios"] == {str(second.id): fresh["methodology"]}
                assert history[3]["methodology"]["scenarios"] == {}
                assert parse_execution_plan(json.dumps(history[3]["plan"])) == original
    finally:
        await _drop(owner, tenant_id)
