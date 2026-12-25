"""P22-T70 DB, Web & Agent tests: Variant A sync, drift detection, methodology overrides, and non-destructive rollback."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app.agent.tools import TOOL_REGISTRY
from app.agent.toolset import scenarios as scenario_tools
from app.agent.toolset import work_tasks as work_task_tools
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import operator_permission_scope, permission_scope
from app.core.pii import decrypt_pii, encrypt_pii
from app.core.tenant_context import tenant_scope
from app.models import AgentScenario, LLMModel, LLMProvider, Platform, Source, TaskPlanRevision
from app.models.llm.llm_catalog import PERSONAL_CATALOG_KIND, LLMCatalog
from app.models.planner import Task, TaskPlanBinding, TaskRun, TaskTrigger
from app.schemas.work_tasks import WorkTaskCreate
from app.services.task_execution_plans import (
    detect_scenario_drift,
    diff_methodology_snapshots,
    execution_plan_service,
    methodology_fingerprint,
    methodology_snapshot_from_scenario,
)
from app.types import SourceType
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


def test_methodology_fingerprint_diff_and_drift_detection():
    sc_v1 = AgentScenario(
        id=42,
        name="Анализ отзывов",
        task_type="social",
        thinking_effort="medium",
        content_types=["posts"],
        analysis_types=["sentiment", "topics"],
        scope={"sentiment": {"categories": ["negative", "positive"]}},
        base_prompt="Найди жалобы клиентов.",
        is_active=True,
    )
    snap1 = methodology_snapshot_from_scenario(sc_v1)
    assert methodology_fingerprint(snap1) == methodology_fingerprint(dict(snap1))

    sc_v2 = AgentScenario(
        id=42,
        name="Анализ отзывов",
        task_type="social",
        thinking_effort="high",
        content_types=["text", "image"],
        analysis_types=["sentiment", "topics", "toxicity"],
        scope={"sentiment": {"categories": ["negative", "positive"]}},
        base_prompt="Найди жалобы и критичные проблемы клиентов.",
        text_llm_model_id=99,
        is_active=True,
    )
    snap2 = methodology_snapshot_from_scenario(sc_v2)
    tags = diff_methodology_snapshots(snap1, snap2)
    assert tags == ["промпт", "направления", "медиа", "модель", "глубина"]

    definition = {
        "plan": {
            "version": 1,
            "steps": [{"name": "analyze", "operation": "social.analyze", "scenario_id": 42}],
            "bindings": [],
            "trigger": {"type": "once"},
        },
        "methodology": {"renderer_version": 1, "scenarios": {"42": snap1}},
        "revision_meta": {"source": "initial", "is_task_override": False},
    }
    drift = detect_scenario_drift(definition, {42: sc_v2})
    assert drift is not None
    assert drift["drifted"] is True
    assert drift["show_banner"] is True
    assert drift["diff_tags"] == tags

    # Task-local override suppresses the drift banner even when live scenario differs
    override_def = {**definition, "revision_meta": {"source": "task_override", "is_task_override": True}}
    drift_override = detect_scenario_drift(override_def, {42: sc_v2})
    assert drift_override is not None
    assert drift_override["drifted"] is True
    assert drift_override["show_banner"] is False
    assert drift_override["is_task_override"] is True


def _build_social_plan_payload(scenario: AgentScenario, source_id: int, *, payer_user_id: int | None = None) -> dict:
    snap = methodology_snapshot_from_scenario(scenario)
    payload: dict = {
        "plan": {
            "version": 1,
            "dry_run": False,
            "pay_with_own_account": False,
            "trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "UTC"},
            "bindings": [
                {
                    "name": f"source_{source_id}",
                    "capability": "vk.posts.read",
                    "resource_id": source_id,
                    "vk_access": {"mode": "api"},
                }
            ],
            "steps": [
                {
                    "name": "collect",
                    "operation": "social.collect",
                    "bindings": [f"source_{source_id}"],
                    "window": {"type": "rolling", "days": 7},
                },
                {
                    "name": "analyze",
                    "operation": "social.analyze",
                    "inputs": {"posts": ["collect"]},
                    "scenario_id": scenario.id,
                },
            ],
        },
        "methodology": {"renderer_version": 1, "scenarios": {str(scenario.id): snap}},
        "revision_meta": {"source": "initial", "is_task_override": False},
    }
    if payer_user_id is not None:
        payload["payer_user_id"] = payer_user_id
    return payload


@pytest.mark.tenancy
@pytest.mark.asyncio
async def test_variant_a_sync_drift_override_and_non_destructive_rollback(monkeypatch):
    from app.api.v2 import tasks as tasks_v2

    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    # Keep the original VK pin without relying on the developer's installation.
    monkeypatch.setattr(settings, "VK_SERVICE_KEY", None)
    owner = member = None
    owner_tid = None
    created_scenario_ids: list[int] = []
    created_source_ids: list[int] = []
    created_task_ids: list[int] = []
    created_model_ids: list[int] = []
    created_provider_ids: list[int] = []
    created_catalog_ids: list[int] = []

    try:
        async with await _client() as client:
            owner, owner_tid = await _register(client, "T70Owner")
            member = await _invitee("T70Member", WorkspaceRoleType.ANALYST, owner_tid, "secret-password-1")

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                platform = await Platform.objects.filter(platform_type="vk").first()
                if platform is None:
                    platform = await Platform.objects.filter(name="vk").first()
                if platform is None:
                    platform = await Platform.objects.all().first()
                assert platform is not None

                src = await Source.objects.create(
                    platform_id=platform.id,
                    tenant_id=owner_tid,
                    source_type=SourceType.GROUP,
                    external_id=f"club_{owner_tid}_t70",
                    name="T70 Источник",
                    owner_user_id=None,
                    is_active=True,
                )
                created_source_ids.append(src.id)

                sc = await AgentScenario.objects.create(
                    tenant_id=owner_tid,
                    name=_name("T70-Scenario"),
                    description="Базовый сценарий T70",
                    task_type="social",
                    thinking_effort="medium",
                    content_types=["posts"],
                    analysis_types=["sentiment"],
                    scope={"sentiment": {"categories": ["negative", "positive"]}, "prompt_variables": ["platform"]},
                    base_prompt="Исходный промпт v1.",
                    max_tokens=1234,
                    summary_prompt="Сохраняемый сводный промпт.",
                    media_overrides={"image": "Сохраняемый промпт изображения."},
                    is_active=True,
                )
                created_scenario_ids.append(sc.id)

                # Personal model owned by owner (inaccessible to member as payer)
                async with async_session_maker() as session, session.begin():
                    cat = LLMCatalog(
                        kind=PERSONAL_CATALOG_KIND,
                        owner_user_id=owner.id,
                        is_active=True,
                    )
                    session.add(cat)
                    await session.flush()
                    created_catalog_ids.append(cat.id)

                    prov = LLMProvider(
                        catalog_id=cat.id,
                        owner_user_id=owner.id,
                        uid=f"t70-prov-{owner.id}",
                        name="Owner Personal Provider",
                        api_format="openai",
                        base_url="https://api.example.invalid/v1",
                        is_active=True,
                    )
                    session.add(prov)
                    await session.flush()
                    created_provider_ids.append(prov.id)

                    personal_model = LLMModel(
                        owner_user_id=owner.id,
                        provider_id=prov.id,
                        catalog_id=cat.id,
                        name="Owner Personal Model",
                        model_id="gpt-owner-t70",
                        capabilities=["text"],
                        use_count=5,
                        fail_count=0,
                        is_active=True,
                    )
                    session.add(personal_model)
                    await session.flush()
                    created_model_ids.append(personal_model.id)

                # Task 1: owner-owned scheduled task
                t1 = await tasks_v2.create_task(WorkTaskCreate(title="Задача владельца T70"))
                created_task_ids.append(t1.id)

                async with async_session_maker() as session, session.begin():
                    p1 = _build_social_plan_payload(sc, src.id, payer_user_id=owner.id)
                    session.add(
                        TaskPlanRevision(
                            tenant_id=owner_tid,
                            task_id=t1.id,
                            revision=1,
                            scheduled_principal_id=owner.id,
                            definition_encrypted=encrypt_pii(json.dumps(p1, ensure_ascii=False)),
                        )
                    )
                    await session.flush()
                    session.add(
                        TaskPlanBinding(
                            tenant_id=owner_tid,
                            task_id=t1.id,
                            revision=1,
                            name=f"source_{src.id}",
                            kind="social_source",
                            source_id=src.id,
                        )
                    )
                    session.add(
                        TaskTrigger(
                            tenant_id=owner_tid,
                            task_id=t1.id,
                            revision=1,
                            principal_id=owner.id,
                            cron_expression="0 9 * * *",
                            timezone_name="UTC",
                            enabled=True,
                            next_due_at=datetime.now(timezone.utc) + timedelta(hours=1),
                        )
                    )
                    # Record a historical TaskRun on v1
                    session.add(
                        TaskRun(
                            tenant_id=owner_tid,
                            task_id=t1.id,
                            revision=1,
                            manual_actor_id=owner.id,
                            request_key="t70-run-v1",
                            fingerprint="fp-t70-v1",
                            principal_id=owner.id,
                            payer_user_id=owner.id,
                            status="done",
                            effective_at=datetime.now(timezone.utc),
                            admitted_inputs_encrypted=encrypt_pii("{}"),
                        )
                    )

            # Task 2: analyst-owned shared task (payer=member)
            with tenant_scope(owner_tid), permission_scope(member, member_grants=workspace_grants("analyst")):
                t2 = await tasks_v2.create_task(WorkTaskCreate(title="Задача участника T70", visibility="shared"))
                created_task_ids.append(t2.id)
                async with async_session_maker() as session, session.begin():
                    p2 = _build_social_plan_payload(sc, src.id, payer_user_id=member.id)
                    session.add(
                        TaskPlanRevision(
                            tenant_id=owner_tid,
                            task_id=t2.id,
                            revision=1,
                            scheduled_principal_id=member.id,
                            definition_encrypted=encrypt_pii(json.dumps(p2, ensure_ascii=False)),
                        )
                    )
                    await session.flush()
                    session.add(
                        TaskPlanBinding(
                            tenant_id=owner_tid,
                            task_id=t2.id,
                            revision=1,
                            name=f"source_{src.id}",
                            kind="social_source",
                            source_id=src.id,
                        )
                    )

            # Private tasks belonging to another member must not appear in sync receipts,
            # even if a caller guesses their IDs.
            with tenant_scope(owner_tid), permission_scope(member, member_grants=workspace_grants("analyst")):
                hidden_task = await tasks_v2.create_task(WorkTaskCreate(title="Private methodology task T70"))
                created_task_ids.append(hidden_task.id)

            from app.types import ActionType

            restricted_grants = workspace_grants("owner") - {("plannertask", ActionType.UPDATE)}
            with tenant_scope(owner_tid), permission_scope(owner, member_grants=restricted_grants):
                permission_receipt = await execution_plan_service.sync_scenario_to_tasks(sc.id, task_ids=[t1.id])
                assert permission_receipt["synced"] == []
                assert [item["reason"] for item in permission_receipt["skipped"]] == ["permission_denied"]

            # 1. AC1: Variant A sync on scenario save — selects personal_model (eligible for owner, ineligible for member)
            sc_page = await client.get(f"/scenarios/{sc.id}")
            assert sc_page.status_code == 200
            assert "Применить изменения к активным задачам" in sc_page.text
            sc_csrf = CSRF_RE.search(sc_page.text).group(1)

            sync_resp = await client.post(
                f"/scenarios/{sc.id}",
                data={
                    "_csrf": sc_csrf,
                    "name": sc.name,
                    "thinking_effort": "high",
                    "include_media_present": "1",
                    "is_active": "on",
                    "visual_scope_present": "1",
                    "analysis_types": ["sentiment"],
                    "scope_sentiment_categories": ["negative", "positive"],
                    "prompt_variables_present": "1",
                    "prompt_variables": ["platform"],
                    "base_prompt": "Обновлённый промпт v2.",
                    "summary_prompt": "Сохраняемый сводный промпт.",
                    "media_overrides_image": "Сохраняемый промпт изображения.",
                    "llm_model_id": str(personal_model.id),
                    "sync_apply": "1",
                    "sync_task_ids": [str(t1.id), str(t2.id), str(hidden_task.id)],
                },
            )
            assert sync_resp.status_code == 200
            assert "Обновлены активные задачи: 1" in sync_resp.text
            assert "Private methodology task T70" not in sync_resp.text
            assert "Пропущены задачи (1)" in sync_resp.text

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                rev_t1 = await execution_plan_service.get_reference(t1.id)
                rev_t2 = await execution_plan_service.get_reference(t2.id)
                assert rev_t1 is not None and rev_t1.revision == 2
                assert rev_t2 is not None and rev_t2.revision == 1  # skipped, never silently degraded

                async with async_session_maker() as session:
                    trig = await session.scalar(select(TaskTrigger).where(TaskTrigger.task_id == t1.id))
                    assert trig is not None and trig.revision == 2

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                privacy_receipt = await execution_plan_service.sync_scenario_to_tasks(sc.id, task_ids=[hidden_task.id])
                assert privacy_receipt == {"scenario_id": sc.id, "synced": [], "skipped": [], "unchanged": []}

            # 2. AC2: Edit scenario WITHOUT syncing t1 -> drift banner on /web/tasks/{t1} -> 1-click sync
            sc_page2 = await client.get(f"/scenarios/{sc.id}")
            sc_csrf2 = CSRF_RE.search(sc_page2.text).group(1)
            await client.post(
                f"/scenarios/{sc.id}",
                data={
                    "_csrf": sc_csrf2,
                    "name": sc.name,
                    "thinking_effort": "low",
                    "include_media_present": "1",
                    "is_active": "on",
                    "visual_scope_present": "1",
                    "analysis_types": ["sentiment"],
                    "scope_sentiment_categories": ["negative", "positive"],
                    "prompt_variables_present": "1",
                    "prompt_variables": ["platform"],
                    "base_prompt": "Обновлённый промпт v3 без синка.",
                    "summary_prompt": "Сохраняемый сводный промпт.",
                    "media_overrides_image": "Сохраняемый промпт изображения.",
                    "llm_model_id": str(personal_model.id),
                    "sync_apply": "0",
                },
            )

            task_detail = await client.get(f"/web/tasks/{t1.id}?edit=1")
            assert task_detail.status_code == 200
            assert "Сценарий обновлён" in task_detail.text
            assert "промпт" in task_detail.text
            assert "глубина" in task_detail.text
            assert "data-methodology-sidebar" in task_detail.text
            t_csrf = CSRF_RE.search(task_detail.text).group(1)

            sync_one = await client.post(
                f"/web/tasks/{t1.id}/sync-scenario",
                data={"_csrf": t_csrf},
            )
            assert sync_one.status_code == 200
            assert "Методика задачи обновлена" in sync_one.text
            assert "data-scenario-drift-banner" not in sync_one.text

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                rev_after_sync = await execution_plan_service.get_reference(t1.id)
                assert rev_after_sync is not None and rev_after_sync.revision == 3

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                live_before_override = await AgentScenario.objects.get(id=sc.id)
                assert live_before_override.summary_prompt == "Сохраняемый сводный промпт."
                assert live_before_override.media_overrides == {"image": "Сохраняемый промпт изображения."}
                await AgentScenario.objects.update_by_id(
                    sc.id,
                    summary_prompt="Новый скрытый промпт исходного сценария.",
                    media_overrides={"image": "Новый скрытый промпт изображения."},
                    max_tokens=2222,
                )

            # 3. AC3: Task-local override -> badge shown, live scenario untouched -> Save as new scenario
            t_csrf2 = CSRF_RE.search(sync_one.text).group(1)
            override_resp = await client.post(
                f"/web/tasks/{t1.id}/methodology",
                data={
                    "_csrf": t_csrf2,
                    "save_mode": "task_override",
                    "base_prompt": "Локальная правка только для задачи.",
                    "thinking_effort": "medium",
                    "include_media_present": "1",
                    "visual_scope_present": "1",
                    "analysis_types": ["sentiment", "topics"],
                    "scope_sentiment_categories": ["negative"],
                    "prompt_variables_present": "1",
                    "prompt_variables": ["platform"],
                    "llm_model_id": str(personal_model.id),
                },
            )
            assert override_resp.status_code == 200
            assert "Изменён для задачи" in override_resp.text
            assert "Сохранить как новый сценарий" in override_resp.text

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                live_sc = await AgentScenario.objects.get(id=sc.id)
                assert live_sc.base_prompt == "Обновлённый промпт v3 без синка."
                rev_override = await execution_plan_service.get_reference(t1.id)
                assert rev_override is not None and rev_override.revision == 4

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                async with async_session_maker() as session:
                    current_row = await execution_plan_service._revision(session, await session.get(Task, t1.id))
                    current_definition = json.loads(decrypt_pii(current_row.definition_encrypted))
                preserved = current_definition["methodology"]["scenarios"][str(sc.id)]
                assert preserved["max_tokens"] == 1234
                assert preserved["summary_prompt"] == "Сохраняемый сводный промпт."
                assert preserved["media_overrides"] == {"image": "Сохраняемый промпт изображения."}

            # Restoring a saved pin rechecks access. Neither a missing installation
            # nor a key limited to wall.get may advance the revision or task version.
            from app.services.execution_plan_contracts import ExecutionPlanError

            methods = ["wall.get", "groups.getById", "users.get"]
            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                with pytest.raises(ExecutionPlanError, match="^installation_required$"):
                    await execution_plan_service.rollback_revision(t1.id, 1)
                assert await execution_plan_service.get_reference(t1.id) == rev_override

                monkeypatch.setattr(settings, "VK_SERVICE_KEY", "synthetic-service-key")
                monkeypatch.setattr(settings, "VK_SERVICE_METHOD_SCOPES", {method: [] for method in methods})
                monkeypatch.setattr(settings, "VK_SERVICE_METHOD_GRANTS", ["wall.get"])
                with pytest.raises(ExecutionPlanError, match="^resource_unavailable$"):
                    await execution_plan_service.rollback_revision(t1.id, 1)
                assert await execution_plan_service.get_reference(t1.id) == rev_override

            monkeypatch.setattr(settings, "VK_SERVICE_METHOD_GRANTS", methods)
            # 4. AC4: Non-destructive rollback to v1 -> creates v5 == v1 while v1..v4 & TaskRun remain intact
            t_csrf3 = CSRF_RE.search(override_resp.text).group(1)
            rb_resp = await client.post(
                f"/web/tasks/{t1.id}/revisions/1/rollback",
                data={"_csrf": t_csrf3},
            )
            assert rb_resp.status_code == 200
            assert "Опубликована версия v5 (откат к v1)" in rb_resp.text

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                async with async_session_maker() as session:
                    revs = list(
                        (
                            await session.scalars(
                                select(TaskPlanRevision)
                                .where(TaskPlanRevision.task_id == t1.id)
                                .order_by(TaskPlanRevision.revision)
                            )
                        ).all()
                    )
                    assert [r.revision for r in revs] == [1, 2, 3, 4, 5]
                    def_v1 = json.loads(decrypt_pii(revs[0].definition_encrypted))
                    def_v5 = json.loads(decrypt_pii(revs[4].definition_encrypted))
                    assert def_v5["plan"] == def_v1["plan"]
                    assert def_v5["methodology"] == def_v1["methodology"]
                    assert def_v5["revision_meta"]["source"] == "rollback"
                    assert def_v5["revision_meta"]["rolled_back_from"] == 1

                    runs = list((await session.scalars(select(TaskRun).where(TaskRun.task_id == t1.id))).all())
                    assert len(runs) == 1 and runs[0].revision == 1

                    trig = await session.scalar(select(TaskTrigger).where(TaskTrigger.task_id == t1.id))
                    assert trig is not None and trig.revision == 5

            # Save as new scenario from an override revision (first make another override -> v6, then promote -> v7)
            t_csrf4 = CSRF_RE.search(rb_resp.text).group(1)
            ov2 = await client.post(
                f"/web/tasks/{t1.id}/methodology",
                data={
                    "_csrf": t_csrf4,
                    "save_mode": "task_override",
                    "base_prompt": "Уникальный промпт для нового сценария.",
                    "thinking_effort": "high",
                    "include_media_present": "1",
                    "visual_scope_present": "1",
                    "analysis_types": ["sentiment"],
                    "scope_sentiment_categories": ["positive"],
                    "prompt_variables_present": "1",
                    "prompt_variables": ["platform"],
                    "llm_model_id": str(personal_model.id),
                },
            )
            t_csrf5 = CSRF_RE.search(ov2.text).group(1)
            promote_resp = await client.post(
                f"/web/tasks/{t1.id}/methodology/save-as-scenario",
                data={"_csrf": t_csrf5, "scenario_name": "Выделенный сценарий T70"},
            )
            assert promote_resp.status_code == 200
            assert "Выделенный сценарий T70" in promote_resp.text
            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                promoted = await AgentScenario.objects.filter(
                    tenant_id=owner_tid, name="Выделенный сценарий T70"
                ).first()
                assert promoted is not None
                created_scenario_ids.append(promoted.id)
                await AgentScenario.objects.update_by_id(
                    promoted.id,
                    summary_prompt="Актуальный сводный промпт общего сценария.",
                    media_overrides={"image": "Актуальный промпт изображения общего сценария."},
                    max_tokens=3333,
                )

            # Owner update_scenario save_mode updates live scenario + task revision
            t_csrf6 = CSRF_RE.search(promote_resp.text).group(1)
            upd_sc_resp = await client.post(
                f"/web/tasks/{t1.id}/methodology",
                data={
                    "_csrf": t_csrf6,
                    "save_mode": "update_scenario",
                    "base_prompt": "Обновлённый из задачи общий промпт.",
                    "thinking_effort": "low",
                    "include_media_present": "1",
                    "visual_scope_present": "1",
                    "analysis_types": ["sentiment"],
                    "scope_sentiment_categories": ["negative", "positive"],
                    "prompt_variables_present": "1",
                    "prompt_variables": ["platform"],
                    "llm_model_id": str(personal_model.id),
                },
            )
            assert upd_sc_resp.status_code == 200
            assert "Исходный сценарий и задача обновлены" in upd_sc_resp.text
            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                reloaded_promoted = await AgentScenario.objects.get(id=promoted.id)
                assert reloaded_promoted.base_prompt == "Обновлённый из задачи общий промпт."
                assert reloaded_promoted.thinking_effort == "low"
                assert reloaded_promoted.summary_prompt == "Актуальный сводный промпт общего сценария."
                assert reloaded_promoted.media_overrides == {"image": "Актуальный промпт изображения общего сценария."}
                assert reloaded_promoted.max_tokens == 3333
                async with async_session_maker() as session:
                    stored = await execution_plan_service._revision(session, await session.get(Task, t1.id))
                    updated_snapshot = json.loads(decrypt_pii(stored.definition_encrypted))["methodology"]["scenarios"][
                        str(promoted.id)
                    ]
                assert updated_snapshot["summary_prompt"] == reloaded_promoted.summary_prompt
                assert updated_snapshot["media_overrides"] == reloaded_promoted.media_overrides
                assert updated_snapshot["max_tokens"] == 3333

            # 5. AC5: Agent tools parity
            work_task_tools.register_work_task_tools()
            for tool_name, expected_confirm in (
                ("work_task_revisions", False),
                ("work_task_sync_scenario", True),
                ("work_task_rollback_revision", True),
                ("scenario_sync_tasks", True),
            ):
                assert tool_name in TOOL_REGISTRY
                assert TOOL_REGISTRY[tool_name].confirm is expected_confirm

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                rev_res = await work_task_tools.work_task_revisions(t1.id, limit=10)
                assert "revisions" in rev_res and len(rev_res["revisions"]) >= 6
                sync_res = await scenario_tools.scenario_sync_tasks(promoted.id, task_ids=[t1.id])
                assert sync_res["scenario_id"] == promoted.id
                rb_tool_res = await work_task_tools.work_task_rollback_revision(t1.id, 1)
                assert rb_tool_res["rolled_back_from"] == 1

                # Rollback refusal when referenced scenario in v1 is deactivated
                rev_before_refusal = await execution_plan_service.get_reference(t1.id)
                await AgentScenario.objects.update_by_id(sc.id, is_active=False)
                refused = await work_task_tools.work_task_rollback_revision(t1.id, 1)
                assert "error" in refused
                rev_after_refusal = await execution_plan_service.get_reference(t1.id)
                assert rev_before_refusal is not None and rev_after_refusal is not None
                assert rev_after_refusal.revision == rev_before_refusal.revision

            # 6. Analyst without agentscenario.update is forbidden from update_scenario save_mode
            with tenant_scope(owner_tid), permission_scope(member, member_grants=workspace_grants("analyst")):
                from app.services.ai.scenario_builder import ScenarioDraft

                with pytest.raises(PermissionError, match="scenario_(view|update)_denied"):
                    await execution_plan_service.save_task_methodology(
                        t2.id,
                        draft=ScenarioDraft(name="x", task_type="social", base_prompt="x"),
                        save_mode="update_scenario",
                    )

            async with await _client() as mc:
                await _login(mc, member.username)
                # Obtain a valid CSRF token from the authenticated landing page,
                # independently of the task/scenario route permissions under test.
                mp = await mc.get("/")
                assert mp.status_code == 200
                m_csrf = CSRF_RE.search(mp.text).group(1)
                denied = await mc.post(
                    f"/web/tasks/{t2.id}/methodology",
                    data={
                        "_csrf": m_csrf,
                        "save_mode": "update_scenario",
                        "base_prompt": "Попытка перезаписать общий сценарий",
                        "thinking_effort": "low",
                        "include_media_present": "1",
                        "visual_scope_present": "1",
                        "analysis_types": ["sentiment"],
                        "prompt_variables_present": "1",
                    },
                )
                assert denied.status_code == 403
    finally:
        with operator_permission_scope(), tenant_scope(bypass=True):
            async with async_session_maker() as session, session.begin():
                for tid in created_task_ids:
                    await session.execute(Task.__table__.delete().where(Task.id == tid))
                for sid in created_scenario_ids:
                    await session.execute(AgentScenario.__table__.delete().where(AgentScenario.id == sid))
                for src_id in created_source_ids:
                    await session.execute(Source.__table__.delete().where(Source.id == src_id))
                for mid in created_model_ids:
                    await session.execute(LLMModel.__table__.delete().where(LLMModel.id == mid))
                for pid in created_provider_ids:
                    await session.execute(LLMProvider.__table__.delete().where(LLMProvider.id == pid))
                for cid in created_catalog_ids:
                    await session.execute(LLMCatalog.__table__.delete().where(LLMCatalog.id == cid))
        await _drop(member, owner_tid)
        await _drop(owner, owner_tid)


@pytest.mark.tenancy
@pytest.mark.asyncio
async def test_rollback_realigns_changed_schedule_and_preserves_same_schedule(monkeypatch):
    from app.api.v2 import tasks as tasks_v2
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.planner.canonical_tasks import task_service
    from app.services.task_run_triggers import _next_occurrence, task_trigger_service

    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    owner = tenant_id = task_id = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "T70Schedule")
        plan = {
            "version": 1,
            "steps": [{"name": "read", "operation": "messages.read_connected"}],
            "bindings": [],
            "trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "UTC"},
        }
        with tenant_scope(tenant_id), permission_scope(owner, member_grants=workspace_grants("owner")):
            task = await tasks_v2.create_task(WorkTaskCreate(title="Schedule rollback T70"))
            task_id = task.id
            first = await execution_plan_service.publish(task_id, task.version, json.dumps(plan), require_runnable=True)
            armed = await task_trigger_service.configure(
                task_id, revision=first.revision, expected_version=first.task_version, enabled=True
            )
            changed_plan = {**plan, "trigger": {"type": "schedule", "cron": "13 7 * * 2", "timezone": "Asia/Tokyo"}}
            second = await execution_plan_service.publish(
                task_id, armed.task_version, json.dumps(changed_plan), require_runnable=True
            )
            changed = await task_trigger_service.configure(
                task_id, revision=second.revision, expected_version=second.task_version, enabled=True
            )
            before = datetime.now(timezone.utc)
            restored = await execution_plan_service.rollback_revision(
                task_id, first.revision, expected_version=changed.task_version
            )
            after = datetime.now(timezone.utc)
            async with async_session_maker() as session:
                trigger = await session.scalar(select(TaskTrigger).where(TaskTrigger.task_id == task_id))
                assert trigger.revision == restored["revision"]
                assert (trigger.cron_expression, trigger.timezone_name) == ("0 9 * * *", "UTC")
                restored_due = trigger.next_due_at
                assert restored_due != changed.next_due_at
                assert restored_due in {
                    _next_occurrence("0 9 * * *", "UTC", before),
                    _next_occurrence("0 9 * * *", "UTC", after),
                }
            # A missed persisted slot must not be postponed by a same-cadence rollback.
            overdue_due = restored_due - timedelta(days=2)
            async with async_session_maker() as session, session.begin():
                trigger = await session.scalar(select(TaskTrigger).where(TaskTrigger.task_id == task_id))
                trigger.next_due_at = overdue_due
            same = await execution_plan_service.rollback_revision(
                task_id, first.revision, expected_version=restored["task_version"]
            )
            async with async_session_maker() as session:
                trigger = await session.scalar(select(TaskTrigger).where(TaskTrigger.task_id == task_id))
                assert trigger.revision == same["revision"]
                assert trigger.next_due_at == overdue_due

            # Changed schedules obey the same deadline refusal as explicit arming.
            async with async_session_maker() as session, session.begin():
                row = await session.get(Task, task_id)
                row.due_at = datetime.now(timezone.utc) + timedelta(seconds=1)
            with pytest.raises(ExecutionPlanError, match="schedule_deadline_elapsed"):
                await execution_plan_service.rollback_revision(task_id, second.revision)
            assert (await execution_plan_service.get_reference(task_id)).revision == same["revision"]
            async with async_session_maker() as session, session.begin():
                row = await session.get(Task, task_id)
                row.due_at = None

        # A real scheduler scan consumes only the restored occurrence. No worker
        # or provider is run; the empty connected-account read is merely queued.
        scan_now = datetime.now(timezone.utc)
        with tenant_scope(tenant_id):
            assert await task_trigger_service.tick(tenant_id, scan_now) == {"due": 1, "enqueued": 1, "failed": 0}
            assert await task_trigger_service.tick(tenant_id, scan_now) == {"due": 0, "enqueued": 0, "failed": 0}
        with tenant_scope(tenant_id), permission_scope(owner, member_grants=workspace_grants("owner")):
            async with async_session_maker() as session:
                runs = list((await session.scalars(select(TaskRun).where(TaskRun.task_id == task_id))).all())
                assert len(runs) == 1
                assert runs[0].revision == same["revision"]
                assert runs[0].occurrence_at == overdue_due
                trigger = await session.scalar(select(TaskTrigger).where(TaskTrigger.task_id == task_id))
                assert trigger.next_due_at == _next_occurrence("0 9 * * *", "UTC", scan_now)

            # Restoring a scheduled revision must align a disabled cursor without
            # enabling it after a one-off plan or an explicit pause of scheduling.
            current = await task_service.get(task_id)
            once = await execution_plan_service.publish(
                task_id, current.version, json.dumps({**plan, "trigger": {"type": "once"}})
            )
            disabled = await task_trigger_service.configure(
                task_id, revision=once.revision, expected_version=once.task_version, enabled=False
            )
            final = await execution_plan_service.rollback_revision(
                task_id, first.revision, expected_version=disabled.task_version
            )
            async with async_session_maker() as session:
                trigger = await session.scalar(select(TaskTrigger).where(TaskTrigger.task_id == task_id))
                assert trigger.revision == final["revision"]
                assert trigger.enabled is False
                assert trigger.next_due_at is None
                assert (trigger.cron_expression, trigger.timezone_name) == ("0 9 * * *", "UTC")
    finally:
        with operator_permission_scope(), tenant_scope(bypass=True):
            if task_id is not None:
                async with async_session_maker() as session, session.begin():
                    await session.execute(Task.__table__.delete().where(Task.id == task_id))
        await _drop(owner, tenant_id)
