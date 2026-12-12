"""P22-T67 PostgreSQL tests for PromptVariable auto-injection, global ScenarioTemplate, superuser admin & web routes."""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete

from app.admin.view_modules.scenarios import ScenarioTemplateAdmin
from app.agent.toolset import scenarios as tools
from app.api.v2 import tasks as tasks_v2
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import operator_permission_scope, permission_scope
from app.core.pii import encrypt_pii
from app.core.tenant_context import tenant_scope
from app.models import AgentScenario, ScenarioTemplate
from app.models.planner import Task, TaskPlanRevision
from app.schemas.work_tasks import WorkTaskCreate
from app.services.ai.prompts import PromptBuilder
from app.services.ai.scenario_prompt_composer import compose_scenario_prompt
from app.services.ai.scenario_templates import expand_template_async, load_templates
from app.types import MediaType, PromptVariable
from tests.security.test_web_permissions import CSRF_RE, _client, _drop, _register


def test_prompt_variable_enum_and_auto_injection_without_duplication():
    """AC3: Typed PromptVariable enum + PromptBuilder auto-injects selected vars and `{text}`."""
    social_vars = PromptVariable.for_task_type("social")
    social_keys = [v.value for v in social_vars]
    assert "text" not in social_keys  # auto-included, not manual
    assert "platform" in social_keys
    assert "user_activity_summary" in social_keys
    assert "total_comments" in social_keys
    assert PromptVariable.PLATFORM.label == "Площадка (VK / Telegram / MAX)"

    mail_keys = [v.value for v in PromptVariable.for_task_type("mail")]
    assert "platform" not in mail_keys
    assert "source_name" in mail_keys
    assert "date_range" in mail_keys

    # Clean text-only scenario gets selected prompt_variables + {text} injected automatically
    clean_scenario = SimpleNamespace(
        id=99,
        name="Активность",
        task_type="social",
        thinking_effort="high",
        analysis_types=["sentiment", "topics"],
        scope={"prompt_variables": ["platform", "total_posts", "user_activity_summary"]},
        base_prompt="Проанализируй активность автора по дням.",
        media_overrides={},
        summary_prompt=None,
    )
    rendered = PromptBuilder.get_prompt(
        MediaType.TEXT,
        scenario=clean_scenario,
        text="Пост №1: Дизайнер посетил выставку",
        platform_name="VK",
        source_type="user",
        stats={"total_posts": 7, "user_activity_summary": "5 постов, 2 комментария", "date_range": {}},
    )
    assert "Проанализируй активность автора по дням." in rendered
    assert "Площадка: VK" in rendered
    assert "Количество публикаций: 7" in rendered
    assert "Сводка активности пользователя: 5 постов, 2 комментария" in rendered
    assert "Пост №1: Дизайнер посетил выставку" in rendered

    # Legacy scenario that already contains {text} and {platform} must NOT duplicate them
    legacy_scenario = SimpleNamespace(
        id=100,
        name="Старый",
        task_type="social",
        thinking_effort="medium",
        analysis_types=["sentiment"],
        scope={"prompt_variables": ["platform", "total_posts"]},
        base_prompt="Разбор {platform}:\n{text}",
        media_overrides={},
        summary_prompt=None,
    )
    legacy_rendered = PromptBuilder.get_prompt(
        MediaType.TEXT,
        scenario=legacy_scenario,
        text="УникальныйТекст123",
        platform_name="Telegram",
        source_type="channel",
        stats={"total_posts": 3, "date_range": {}},
    )
    assert legacy_rendered.count("УникальныйТекст123") == 1
    assert "Площадка: Telegram" not in legacy_rendered  # already inline in base_prompt
    assert "Количество публикаций: 3" in legacy_rendered  # not inline -> appended once


def test_scenario_template_admin_is_superuser_only():
    """AC6: Only superusers can access or see ScenarioTemplateAdmin in /admin."""
    view = ScenarioTemplateAdmin()
    req_super = SimpleNamespace(state=SimpleNamespace(admin_user=SimpleNamespace(is_superuser=True)))
    req_admin = SimpleNamespace(state=SimpleNamespace(admin_user=SimpleNamespace(is_superuser=False)))
    req_anon = SimpleNamespace(state=SimpleNamespace(admin_user=None))

    assert view.is_accessible(req_super) is True
    assert view.is_visible(req_super) is True
    assert view.is_accessible(req_admin) is False
    assert view.is_visible(req_admin) is False
    assert view.is_accessible(req_anon) is False
    assert view.is_visible(req_anon) is False


@pytest.mark.asyncio
@pytest.mark.tenancy
async def test_global_templates_seeded_and_used_by_web_and_agent(monkeypatch):
    """AC1, AC3, AC6, AC7: Global templates (fallback + DB), clean prompt compose, web routes & linked task usage."""
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())

    async def _no_llm(*args, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr("app.services.ai.llm_client.chat_with_fallback", _no_llm)

    # 1. Global templates catalog covers all 4 task types with clean text-only prompts
    templates = await load_templates()
    assert len(templates) >= 9
    assert {t["task_type"] for t in templates} == {"social", "mail", "documents", "general"}
    activity_tpl = next(t for t in templates if t["slug"] == "user_activity_tracker")
    assert "{text}" not in activity_tpl["base_prompt"]
    assert "user_activity_summary" in activity_tpl["prompt_variables"]

    # 2. Clean text-only prompt composition preserves user text without {text} clutter
    composed, used_llm = await compose_scenario_prompt(
        name="Анализ событий",
        description="Поиск выставок и поездок",
        task_type="social",
        user_prompt="",
        analysis_types=["topics", "sentiment"],
        include_media=True,
        thinking_effort="high",
        use_llm=False,
    )
    assert used_llm is False
    assert "Анализ событий" in composed
    assert "{text}" not in composed

    uid = uuid4().hex[:8]
    custom_slug = f"custom_tpl_{uid}"
    custom_tpl_id: int | None = None
    sc_id: int | None = None
    task_id: int | None = None
    owner = None
    owner_tid = None

    try:
        async with async_session_maker() as session, session.begin():
            tpl_row = ScenarioTemplate(
                slug=custom_slug,
                name=f"Кастомный шаблон {uid}",
                description="Добавлен суперпользователем в админке",
                task_type="social",
                thinking_effort="high",
                include_media=True,
                content_types=["text", "image", "video"],
                analysis_types=["sentiment", "brand_mentions"],
                prompt_variables=["platform", "date_range", "brands"],
                scope={},
                base_prompt="Проверь тональность и упоминания брендов.",
                is_active=True,
                sort_order=5,
            )
            session.add(tpl_row)
            await session.flush()
            custom_tpl_id = tpl_row.id

        # Verify live DB templates are read with source == "db"
        live_db_templates = await load_templates()
        assert any(t["slug"] == custom_slug and t["source"] == "db" for t in live_db_templates)

        async with await _client() as client:
            owner, owner_tid = await _register(client, f"T67{uid}")

            # 3. Chat agent tools see the DB template created in admin & create a workspace copy
            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                tpl_resp = await tools.scenario_templates()
                assert custom_slug in [t["key"] for t in tpl_resp["templates"]]

                expanded = await expand_template_async(custom_slug)
                assert expanded.name == f"Кастомный шаблон {uid}"
                assert expanded.prompt_variables == ["platform", "date_range", "brands"]

                created_from_tpl = await tools.scenario_create(
                    name=f"Из админ-шаблона {uid}",
                    template_key=custom_slug,
                )
                assert "error" not in created_from_tpl
                sc_id = created_from_tpl["scenario"]["id"]

                # Link an open canonical Task via TaskPlanRevision
                task = await tasks_v2.create_task(WorkTaskCreate(title=f"Активный мониторинг {uid}"))
                task_id = task.id
                plan_payload = {
                    "plan": {
                        "version": 1,
                        "dry_run": True,
                        "bindings": [
                            {
                                "name": "vk",
                                "capability": "vk.posts.read",
                                "resource_id": 1,
                                "vk_access": {"mode": "api"},
                            }
                        ],
                        "steps": [
                            {
                                "name": "collect",
                                "operation": "social.collect",
                                "bindings": ["vk"],
                                "window": {"type": "rolling", "days": 7},
                            },
                            {
                                "name": "analyze",
                                "operation": "social.analyze",
                                "inputs": {"posts": ["collect"]},
                                "scenario_id": sc_id,
                            },
                        ],
                    }
                }
                async with async_session_maker() as session, session.begin():
                    session.add(
                        TaskPlanRevision(
                            tenant_id=owner_tid,
                            task_id=task.id,
                            revision=1,
                            definition_encrypted=encrypt_pii(json.dumps(plan_payload, ensure_ascii=False)),
                        )
                    )

            # 4. Web routes: list, new?template=..., GET detail with usage sidebar, POST save with prompt_variables
            r_list = await client.get("/scenarios")
            assert r_list.status_code == 200
            assert f"Из админ-шаблона {uid}" in r_list.text
            assert f"Кастомный шаблон {uid}" in r_list.text
            assert "Базовый шаблон" in r_list.text

            r_new = await client.get(f"/scenarios/new?template={custom_slug}")
            assert r_new.status_code == 200
            assert f"Кастомный шаблон {uid}" in r_new.text
            assert 'id="scenario-editor-config"' in r_new.text
            assert 'x-data="scenarioEditor()"' in r_new.text

            r_detail = await client.get(f"/scenarios/{sc_id}")
            assert r_detail.status_code == 200
            assert 'id="scenario-usage-panel"' in r_detail.text
            assert f"Активный мониторинг {uid}" in r_detail.text
            assert 'data-scenario-tab="main"' in r_detail.text
            assert 'data-scenario-tab="prompt"' in r_detail.text
            assert 'data-scenario-tab="model"' in r_detail.text
            assert 'id="sc-model-id-trigger"' in r_detail.text
            assert 'id="sc-effort-select-trigger"' in r_detail.text

            csrf = CSRF_RE.search(r_detail.text).group(1)
            r_save = await client.post(
                f"/scenarios/{sc_id}",
                data={
                    "_csrf": csrf,
                    "name": f"Обновлённый {uid}",
                    "description": "С переменными",
                    "task_type": "social",
                    "thinking_effort": "low",
                    "include_media_present": "1",
                    "include_media": "on",
                    "is_active": "on",
                    "analysis_types": ["sentiment", "topics"],
                    "prompt_variables_present": "1",
                    "prompt_variables": ["platform", "user_activity_summary", "total_comments"],
                    "base_prompt": "Чистая текстовая инструкция без скобок.",
                },
                follow_redirects=False,
            )
            assert r_save.status_code == 302

            with tenant_scope(owner_tid):
                saved = await AgentScenario.objects.get(id=sc_id)
                assert saved is not None
                assert saved.name == f"Обновлённый {uid}"
                assert saved.thinking_effort == "low"
                assert saved.base_prompt == "Чистая текстовая инструкция без скобок."
                assert saved.scope["prompt_variables"] == ["platform", "user_activity_summary", "total_comments"]
    finally:
        async with async_session_maker() as session, session.begin():
            if task_id is not None:
                await session.execute(delete(TaskPlanRevision).where(TaskPlanRevision.task_id == task_id))
                await session.execute(delete(Task).where(Task.id == task_id))
            if custom_tpl_id is not None:
                await session.execute(delete(ScenarioTemplate).where(ScenarioTemplate.id == custom_tpl_id))
        with operator_permission_scope(), tenant_scope(bypass=True):
            if sc_id is not None:
                await AgentScenario.objects.filter(id=sc_id).delete()
        if owner is not None and owner_tid is not None:
            await _drop(owner, owner_tid)
