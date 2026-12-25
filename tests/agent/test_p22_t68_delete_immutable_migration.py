"""P22-T68 DB & backend tests: prompt cleanup, numbered draft duplicate, immutable task_type, visual scope, toggle & safe delete."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app.agent.toolset import scenarios as tools
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import operator_permission_scope, permission_scope
from app.core.pii import encrypt_pii
from app.core.tenant_context import tenant_scope
from app.models import AgentScenario, AIAnalytics, Platform, Source, TaskPlanRevision
from app.models.planner import Task, TaskPlanBinding, TaskTrigger
from app.schemas.work_tasks import WorkTaskCreate
from app.services.ai.scenario import next_copy_name, scenario_service
from app.services.ai.scenario_prompt_composer import clean_legacy_prompt
from app.services.task_chat import _latest_definition
from app.types import PlatformType, SourceType
from tests.security.test_web_permissions import (
    CSRF_RE,
    WorkspaceRoleType,
    _client,
    _drop,
    _invitee,
    _login,
    _name,
    _register,
)
from tests.shared.legacy_schedules import schedule_rows
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.legacy_task_deletion import delete_legacy_schedule


def test_clean_legacy_prompt_and_next_copy_name():
    raw = (
        "Проанализируй упоминания бренда в контенте из {platform}:\n\n"
        "КОНТЕНТ:\n{text}\n\n"
        "Для каждого упоминания определи контекст и тональность."
    )
    cleaned, extracted = clean_legacy_prompt(raw, task_type="social")
    assert cleaned is not None
    assert "{text}" not in cleaned
    assert "{platform}" not in cleaned
    assert "КОНТЕНТ:" not in cleaned
    assert "в публикациях" in cleaned
    assert "Для каждого упоминания определи контекст и тональность." in cleaned
    assert "platform" in extracted

    # Idempotent on already clean prompt
    cleaned2, extracted2 = clean_legacy_prompt(cleaned, task_type="social")
    assert cleaned2 == cleaned
    assert extracted2 == []

    # Sequential copy numbering
    assert next_copy_name("Мониторинг бренда", []) == "Мониторинг бренда (копия 1)"
    assert next_copy_name("Мониторинг бренда", ["Мониторинг бренда (копия 1)"]) == "Мониторинг бренда (копия 2)"
    assert (
        next_copy_name("Мониторинг бренда (копия 1)", ["Мониторинг бренда (копия 1)", "Мониторинг бренда (копия 2)"])
        == "Мониторинг бренда (копия 3)"
    )
    assert next_copy_name("Отчёт (копия)", ["Отчёт (копия 1)"]) == "Отчёт (копия 2)"


@pytest.mark.tenancy
@pytest.mark.asyncio
async def test_draft_duplicate_immutable_task_type_visual_scope_and_toggle(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    owner = viewer = None
    owner_tid = None
    created_ids: list[int] = []
    try:
        async with await _client() as client:
            owner, owner_tid = await _register(client, "T68Web")
            viewer = await _invitee("T68Viewer", WorkspaceRoleType.VIEWER, owner_tid, "secret-password-1")

            # 1. Create scenario via web form with visual scope controls + thinking effort slider
            new_page = await client.get("/scenarios/new")
            assert new_page.status_code == 200
            csrf = CSRF_RE.search(new_page.text).group(1)

            create_resp = await client.post(
                "/scenarios/new",
                data={
                    "_csrf": csrf,
                    "name": "Отзывы и токсичность",
                    "description": "Проверка визуальных параметров",
                    "task_type": "social",
                    "thinking_effort": "high",
                    "include_media_present": "1",
                    "include_media": "on",
                    "is_active": "on",
                    "visual_scope_present": "1",
                    "analysis_types": ["sentiment", "topics", "keywords", "toxicity", "intent"],
                    "scope_sentiment_categories": ["negative", "positive"],
                    "scope_topic_presets": ["Цены и акции", "Сервис и поддержка"],
                    "scope_custom_topics": "Возвраты, Бонусы",
                    "scope_max_topics": "7",
                    "scope_max_keywords": "22",
                    "scope_custom_keywords": "брак, скидка",
                    "scope_toxicity_level": "high",
                    "scope_intent_categories": ["purchase", "complaint"],
                    "scope_custom_intents": "Партнёрство",
                    "scope_event_based": "on",
                    "scope_relevance_filter": "on",
                    "scope_min_confidence": "80",
                    "prompt_variables_present": "1",
                    "prompt_variables": ["platform", "date_range"],
                    "base_prompt": "Оцени тональность и выяви жалобы клиентов.",
                },
            )
            assert create_resp.status_code == 200

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                sc = await AgentScenario.objects.filter(tenant_id=owner_tid, name="Отзывы и токсичность").first()
                assert sc is not None
                created_ids.append(sc.id)
                assert sc.task_type == "social"
                assert sc.thinking_effort == "high"
                assert sc.scope["sentiment"]["categories"] == ["negative", "positive"]
                assert sc.scope["topics"]["preset_topics"] == ["Цены и акции", "Сервис и поддержка"]
                assert sc.scope["topics"]["custom_topics"] == ["Возвраты", "Бонусы"]
                assert sc.scope["topics"]["max_topics"] == 7
                assert sc.scope["keywords"]["max_keywords"] == 22
                assert sc.scope["keywords"]["custom_keywords"] == ["брак", "скидка"]
                assert sc.scope["toxicity"]["level"] == "high"
                assert sc.scope["toxicity"]["threshold"] == 0.85
                assert sc.scope["intent"]["intent_types"] == ["purchase", "complaint"]
                assert sc.scope["intent"]["custom_intents"] == ["Партнёрство"]
                assert sc.scope["event_based"] is True
                assert sc.scope["relevance_filter"] is True
                assert sc.scope["min_confidence"] == 0.8

            # 2. Immutable task_type across Web POST, ScenarioService, and Agent tool
            detail_page = await client.get(f"/scenarios/{sc.id}")
            assert detail_page.status_code == 200
            save_csrf = CSRF_RE.search(detail_page.text).group(1)
            tamper_resp = await client.post(
                f"/scenarios/{sc.id}",
                data={
                    "_csrf": save_csrf,
                    "name": "Отзывы и токсичность (ред)",
                    "task_type": "mail",  # attempted tamper must be ignored
                    "thinking_effort": "low",
                    "include_media_present": "1",
                    "is_active": "on",
                    "visual_scope_present": "1",
                    "analysis_types": ["sentiment"],
                    "scope_sentiment_categories": ["negative"],
                    "base_prompt": "Оцени негатив.",
                },
            )
            assert tamper_resp.status_code == 200
            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                reloaded = await AgentScenario.objects.get(id=sc.id)
                assert reloaded.name == "Отзывы и токсичность (ред)"
                assert reloaded.task_type == "social", "task_type must remain immutable on web save"
                assert reloaded.thinking_effort == "low"

                with pytest.raises(ValueError, match="Тип задачи нельзя изменить"):
                    await scenario_service.update_scenario(sc.id, task_type="documents")

                tool_err = await tools.scenario_update(sc.id, {"task_type": "documents"})
                assert "нельзя изменить" in tool_err["error"].lower()

            # 3. Draft-only duplicate opens /scenarios/new?duplicate_from={id} without creating DB row
            dup_draft = await client.get(f"/scenarios/new?duplicate_from={sc.id}")
            assert dup_draft.status_code == 200
            assert "Отзывы и токсичность (ред) (копия 1)" in dup_draft.text
            assert "data-duplicate-draft-banner" in dup_draft.text
            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                assert await AgentScenario.objects.filter(tenant_id=owner_tid).count() == 1

            # 4. Toggle active from list actions menu
            list_page = await client.get("/scenarios")
            list_csrf = CSRF_RE.search(list_page.text).group(1)
            t1 = await client.post(f"/scenarios/{sc.id}/toggle-active", data={"_csrf": list_csrf})
            assert t1.status_code == 200
            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                assert (await AgentScenario.objects.get(id=sc.id)).is_active is False

            t2 = await client.post(f"/scenarios/{sc.id}/toggle-active", data={"_csrf": list_csrf})
            assert t2.status_code == 200
            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                assert (await AgentScenario.objects.get(id=sc.id)).is_active is True

            # Viewer cannot toggle active
            async with await _client() as vc:
                await _login(vc, viewer.username)
                vp = await vc.get("/scenarios")
                v_csrf = CSRF_RE.search(vp.text).group(1)
                v_tog = await vc.post(f"/scenarios/{sc.id}/toggle-active", data={"_csrf": v_csrf})
                assert v_tog.status_code == 403
    finally:
        with operator_permission_scope(), tenant_scope(bypass=True):
            for sid in created_ids:
                await AgentScenario.objects.filter(id=sid).delete()
        await _drop(viewer, owner_tid)
        await _drop(owner, owner_tid)


@pytest.mark.tenancy
@pytest.mark.asyncio
async def test_safe_delete_pauses_detaches_active_tasks_and_preserves_history(monkeypatch):
    """AC4: deleting a scenario pauses open canonical + legacy tasks, sets scenario=NULL, and keeps tasks & analytics."""
    from app.api.v2 import tasks as tasks_v2

    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    owner = viewer = other = None
    owner_tid = other_tid = None
    scenario_id = task_id = legacy_task_id = analytics_id = source_id = None
    try:
        async with await _client() as c_other:
            other, other_tid = await _register(c_other, "T68DelOther")

        async with await _client() as client:
            owner, owner_tid = await _register(client, "T68DelOwn")
            viewer = await _invitee("T68DelViewer", WorkspaceRoleType.VIEWER, owner_tid, "secret-password-1")

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                sc = await AgentScenario.objects.create(
                    tenant_id=owner_tid,
                    name=_name("to-delete"),
                    description="Сценарий для безопасного удаления",
                    task_type="social",
                    thinking_effort="medium",
                    content_types=["text"],
                    analysis_types=["sentiment"],
                    base_prompt="Анализируй отзывы.",
                    is_active=True,
                )
                scenario_id = sc.id

                platform = await Platform.objects.get(platform_type=PlatformType.VK)
                assert platform is not None
                source = await Source.objects.create(
                    tenant_id=owner_tid,
                    platform_id=platform.id,
                    name=_name("del-src"),
                    external_id=_name("ext-src"),
                    source_type=SourceType.GROUP,
                )
                source_id = source.id

                # 1. Create active canonical task with schedule trigger and TaskPlanRevision bound to scenario_id
                task = await tasks_v2.create_task(WorkTaskCreate(title="Активная задача мониторинга"))
                task_id = task.id
                plan_payload = {
                    "plan": {
                        "version": 1,
                        "dry_run": False,
                        "trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "UTC"},
                        "bindings": [
                            {
                                "name": "vk_src",
                                "capability": "vk.posts.read",
                                "resource_id": source_id,
                                "vk_access": {"mode": "api"},
                            }
                        ],
                        "steps": [
                            {
                                "name": "read_posts",
                                "operation": "social.collect",
                                "bindings": ["vk_src"],
                                "window": {"type": "rolling", "days": 7},
                            },
                            {
                                "name": "analyze",
                                "operation": "social.analyze",
                                "inputs": {"posts": ["read_posts"]},
                                "scenario_id": scenario_id,
                            },
                        ],
                    },
                    "methodology": {"renderer_version": 1, "scenarios": {str(scenario_id): {"id": scenario_id}}},
                }
                async with async_session_maker() as session, session.begin():
                    row = await session.scalar(select(Task).where(Task.id == task_id, Task.tenant_id == owner_tid))
                    row.status = "in_progress"
                    session.add(
                        TaskPlanRevision(
                            tenant_id=owner_tid,
                            task_id=task_id,
                            revision=1,
                            scheduled_principal_id=owner.id,
                            definition_encrypted=encrypt_pii(json.dumps(plan_payload, ensure_ascii=False)),
                        )
                    )
                    await session.flush()
                    session.add(
                        TaskTrigger(
                            tenant_id=owner_tid,
                            task_id=task_id,
                            revision=1,
                            principal_id=owner.id,
                            cron_expression="0 9 * * *",
                            timezone_name="UTC",
                            enabled=True,
                            next_due_at=datetime.now(timezone.utc) + timedelta(hours=1),
                        )
                    )

                # 2. Create active legacy AgentTask bound to scenario_id
                legacy = await create_legacy_schedule(
                    tenant_id=owner_tid,
                    name=_name("legacy-bound"),
                    agent_scenario_id=scenario_id,
                    job_type="analyze",
                    cron_expr="0 9 * * *",
                    is_active=True,
                )
                legacy_task_id = legacy.id

                # 3. Create historical AIAnalytics row to prove results survive deletion
                analytics = await AIAnalytics.objects.create(
                    tenant_id=owner_tid,
                    source_id=source.id,
                    summary_data={"summary": "Исторический результат анализа"},
                )
                analytics_id = analytics.id

            # Viewer cannot delete (403)
            async with await _client() as vc:
                await _login(vc, viewer.username)
                vp = await vc.get(f"/scenarios/{scenario_id}")
                v_csrf = CSRF_RE.search(vp.text).group(1)
                v_del = await vc.post(f"/scenarios/{scenario_id}/delete", data={"_csrf": v_csrf})
                assert v_del.status_code == 403

            # Foreign workspace cannot delete
            async with await _client() as oc:
                await _login(oc, other.username)
                op = await oc.get("/scenarios")
                o_csrf = CSRF_RE.search(op.text).group(1)
                await oc.post(f"/scenarios/{scenario_id}/delete", data={"_csrf": o_csrf})
            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                assert await AgentScenario.objects.get(id=scenario_id) is not None

            # Owner deletes scenario via POST /scenarios/{id}/delete
            detail = await client.get(f"/scenarios/{scenario_id}")
            csrf = CSRF_RE.search(detail.text).group(1)
            del_resp = await client.post(f"/scenarios/{scenario_id}/delete", data={"_csrf": csrf})
            assert del_resp.status_code == 200
            assert "Приостановлено связанных задач: 2" in del_resp.text

            with operator_permission_scope(), tenant_scope(bypass=True):
                # Scenario is deleted
                assert await AgentScenario.objects.get(id=scenario_id) is None

                # Canonical task is preserved, paused, moved to todo, trigger disabled, revision 2 detached cleanly!
                async with async_session_maker() as session:
                    t_row = await session.scalar(select(Task).where(Task.id == task_id))
                    assert t_row is not None
                    assert t_row.paused_at is not None
                    assert t_row.status == "todo"
                    assert "удалён" in (t_row.pause_comment_encrypted or "").lower()

                    trig = await session.scalar(select(TaskTrigger).where(TaskTrigger.task_id == task_id))
                    assert trig is not None
                    assert trig.enabled is False
                    assert trig.next_due_at is None
                    assert trig.revision == 2

                    revs = list(
                        (
                            await session.scalars(
                                select(TaskPlanRevision)
                                .where(TaskPlanRevision.task_id == task_id)
                                .order_by(TaskPlanRevision.revision)
                            )
                        ).all()
                    )
                    assert [r.revision for r in revs] == [
                        1,
                        2,
                    ], "History revision 1 preserved and detached revision 2 added"
                    detached_plan, detached_methodology = _latest_definition(revs[-1])
                    assert all(step.scenario_id is None for step in detached_plan.steps)
                    assert len(detached_plan.steps) == 1
                    assert detached_plan.steps[0].operation == "social.collect"
                    assert detached_methodology.get("scenarios") == {}
                    assert detached_plan.bindings[0].resource_id == source_id
                    assert (
                        await session.scalar(
                            select(TaskPlanBinding.source_id).where(
                                TaskPlanBinding.tenant_id == owner_tid,
                                TaskPlanBinding.task_id == task_id,
                                TaskPlanBinding.revision == 2,
                                TaskPlanBinding.name == "vk_src",
                            )
                        )
                        == source_id
                    )

                # Legacy AgentTask preserved, deactivated, and agent_scenario_id set to NULL
                leg_row = await schedule_rows.get(id=legacy_task_id)
                assert leg_row is not None
                assert leg_row.agent_scenario_id is None
                assert leg_row.is_active is False

                # Historical AIAnalytics result preserved intact
                ana_row = await AIAnalytics.objects.get(id=analytics_id)
                assert ana_row is not None
                assert ana_row.summary_data.get("summary") == "Исторический результат анализа"
    finally:
        with operator_permission_scope(), tenant_scope(bypass=True):
            if analytics_id:
                await AIAnalytics.objects.filter(id=analytics_id).delete()
            if source_id:
                await Source.objects.filter(id=source_id).delete()
            if legacy_task_id:
                await delete_legacy_schedule(legacy_task_id)
            if scenario_id:
                await AgentScenario.objects.filter(id=scenario_id).delete()
        await _drop(viewer, owner_tid)
        await _drop(other, other_tid)
        await _drop(owner, owner_tid)
