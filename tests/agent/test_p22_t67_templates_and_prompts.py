"""P22-T67 PostgreSQL tests for PromptVariable auto-injection, global ScenarioTemplate, superuser admin & web routes."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.admin.view_modules.scenarios import ScenarioTemplateAdmin
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.core.workspace_grants import workspace_grants
from app.models import AgentScenario, ScenarioTemplate, TaskPlanRevision, Tenant, User
from app.models.planner import Task
from app.services.ai.prompts import PromptBuilder
from app.services.ai.scenario_prompt_composer import compose_scenario_prompt
from app.services.ai.scenario_templates import expand_template_async, load_templates
from app.services.planner.canonical_tasks import task_service
from app.services.task_execution_plans import ExecutionPlan, PlanStep, serialize_plan
from app.types import MediaType, PromptVariable
from app.web.auth import CSRF_COOKIE, SESSION_COOKIE, session_cookie_value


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
    """AC1, AC3, AC6, AC7: Seeded DB templates, clean prompt compose, web routes & linked task usage."""
    from app.agent.toolset.scenarios import scenario_create, scenario_templates
    from app.main import app as fastapi_app

    # 1. Seeded global ScenarioTemplate rows cover all 4 task types
    db_templates = await load_templates()
    assert len(db_templates) >= 9
    assert {t["task_type"] for t in db_templates} == {"social", "mail", "documents", "general"}
    assert all(t["source"] == "db" for t in db_templates)
    activity_tpl = next(t for t in db_templates if t["slug"] == "user_activity_tracker")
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

    # 3. Create isolated tenant + owner user + custom admin template + linked canonical task
    uid = uuid4().hex[:8]
    tenant = await Tenant.objects.create(name=f"P22T67-{uid}", slug=f"p22t67-{uid}", plan="business")
    user = await User.objects.create_user(
        username=f"p22t67_owner_{uid}",
        password="Password123!",
        email=f"p22t67_{uid}@example.com",
        role="admin",
        tenant_id=tenant.id,
        tenant_role="owner",
    )
    custom_slug = f"custom_tpl_{uid}"
    custom_tpl_id = None
    created_scenario_ids: list[int] = []
    created_task_id: int | None = None

    async def _no_llm(*args, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr("app.services.ai.llm_client.chat_with_fallback", _no_llm)

    try:
        async with async_session_maker() as session:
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
            await session.commit()
            custom_tpl_id = tpl_row.id

        # Chat agent tool sees the DB template created in admin
        with (
            tenant_scope(tenant.id),
            permission_scope(user, member_grants=workspace_grants("owner")),
        ):
            tpl_resp = await scenario_templates()
            slugs = [t["key"] for t in tpl_resp["templates"]]
            assert custom_slug in slugs

            # expand_template_async pulls live DB template
            expanded = await expand_template_async(custom_slug)
            assert expanded.name == f"Кастомный шаблон {uid}"
            assert expanded.prompt_variables == ["platform", "date_range", "brands"]

            created_from_tpl = await scenario_create(
                name=f"Из админ-шаблона {uid}",
                template_key=custom_slug,
            )
            assert "error" not in created_from_tpl
            sc_id = created_from_tpl["scenario"]["id"]
            created_scenario_ids.append(sc_id)

            # Link an open canonical Task via TaskPlanRevision to prove usage sidebar works
            async with async_session_maker() as session:
                task = await task_service.create(
                    session,
                    title=f"Активный мониторинг {uid}",
                    description="Проверка сайдбара использования",
                    status="in_progress",
                )
                created_task_id = task.id
                plan = ExecutionPlan(
                    goal="Проверить активность",
                    steps=(
                        PlanStep(
                            id="s1",
                            operation="vk.posts.read",
                            scenario_id=sc_id,
                            params={"window_type": "since"},
                        ),
                    ),
                )
                session.add(
                    TaskPlanRevision(
                        tenant_id=tenant.id,
                        task_id=task.id,
                        revision=1,
                        scheduled_principal_id=user.id,
                        definition_encrypted=serialize_plan(plan),
                        created_at=datetime.now(timezone.utc),
                    )
                )
                await session.commit()

        # 4. Web routes: list, new?template=..., POST create with prompt_variables, GET detail with usage sidebar
        csrf = f"csrf-{uid}"
        cookies = {
            SESSION_COOKIE: session_cookie_value(user.id, tenant.id),
            CSRF_COOKIE: csrf,
        }
        async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
            # List shows both workspace scenario and global base template
            r_list = await client.get("/web/scenarios", cookies=cookies)
            assert r_list.status_code == 200
            assert f"Из админ-шаблона {uid}" in r_list.text
            assert f"Кастомный шаблон {uid}" in r_list.text
            assert "Базовый шаблон" in r_list.text

            # /web/scenarios/new?template=<custom_slug> prefills from global DB template
            r_new = await client.get(f"/web/scenarios/new?template={custom_slug}", cookies=cookies)
            assert r_new.status_code == 200
            assert f"Кастомный шаблон {uid}" in r_new.text
            assert 'id="scenario-editor-config"' in r_new.text
            assert 'x-data="scenarioEditor()"' in r_new.text

            # Detail page shows linked open canonical task in #scenario-usage-panel and tabbed editor
            r_detail = await client.get(f"/web/scenarios/{sc_id}", cookies=cookies)
            assert r_detail.status_code == 200
            assert 'id="scenario-usage-panel"' in r_detail.text
            assert f"Активный мониторинг {uid}" in r_detail.text
            assert 'data-scenario-tab="main"' in r_detail.text
            assert 'data-scenario-tab="prompt"' in r_detail.text
            assert 'data-scenario-tab="model"' in r_detail.text
            assert 'id="sc-model-id-trigger"' in r_detail.text
            assert 'id="sc-effort-select-trigger"' in r_detail.text

            # POST save updates prompt_variables and clean text base_prompt
            r_save = await client.post(
                f"/web/scenarios/{sc_id}",
                cookies=cookies,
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

        with tenant_scope(tenant.id):
            saved = await AgentScenario.objects.get(id=sc_id)
            assert saved is not None
            assert saved.name == f"Обновлённый {uid}"
            assert saved.thinking_effort == "low"
            assert saved.base_prompt == "Чистая текстовая инструкция без скобок."
            assert saved.scope["prompt_variables"] == ["platform", "user_activity_summary", "total_comments"]
    finally:
        async with async_session_maker() as session:
            if created_task_id is not None:
                revs = (
                    await session.scalars(select(TaskPlanRevision).where(TaskPlanRevision.task_id == created_task_id))
                ).all()
                for rev in revs:
                    await session.delete(rev)
                t_obj = await session.get(Task, created_task_id)
                if t_obj is not None:
                    await session.delete(t_obj)
            for sid in created_scenario_ids:
                s_obj = await session.get(AgentScenario, sid)
                if s_obj is not None:
                    await session.delete(s_obj)
            if custom_tpl_id is not None:
                tpl_obj = await session.get(ScenarioTemplate, custom_tpl_id)
                if tpl_obj is not None:
                    await session.delete(tpl_obj)
            await session.commit()
        with tenant_scope(tenant.id, bypass=True):
            await User.objects.delete_user(user.id)
            await Tenant.objects.delete_by_id(tenant.id)
