"""P22-T66 tests: scenario enums, single-model media filtering, prompt composer, AIAnalyzer & chat/web DB parity."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import delete, update

from app.agent import runtime as agent_runtime
from app.agent.prompts import SCENARIO_SECTION, TASK_SECTION
from app.agent.toolset import scenarios as tools
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import operator_permission_scope, permission_scope
from app.core.personal_catalog_context import catalog_execution_scope
from app.core.pii import encrypt_pii
from app.core.tenant_context import tenant_scope
from app.models import AgentScenario, LLMCatalog, LLMModel, LLMProvider
from app.models.planner import Task, TaskPlanRevision
from app.schemas.work_tasks import WorkTaskCreate
from app.services.ai.analyzer import AIAnalyzer
from app.services.ai.prompts import PromptBuilder
from app.services.ai.scenario_capabilities import social_analysis_catalog
from app.services.ai.scenario_models import (
    classify_model_media,
    resolve_single_model_ids,
    select_models_for_scenario,
)
from app.services.ai.scenario_prompt_composer import (
    build_deterministic_prompt,
    compose_scenario_prompt,
)
from app.types import MediaType, ScenarioTaskType, ThinkingEffort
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


def _model_entry(
    mid: int,
    name: str,
    model_id: str,
    *,
    caps: list[str],
    source: str = "plan",
    is_default: bool = False,
    use_count: int = 10,
    fail_count: int = 0,
) -> dict:
    return {
        "id": mid,
        "name": name,
        "model_id": model_id,
        "source": source,
        "source_label": "Тариф" if source == "plan" else "Свой провайдер",
        "is_active": True,
        "is_default": is_default,
        "use_count": use_count,
        "fail_count": fail_count,
        "capabilities": caps,
        **classify_model_media({"capabilities": caps}),
    }


def test_task_type_and_thinking_effort_enums_and_strategies():
    assert [t.value for t in ScenarioTaskType.ordered()] == ["social", "mail", "documents", "general", "crm"]
    assert ScenarioTaskType.normalize("MAIL") == "mail"
    assert ScenarioTaskType.normalize("invalid", default="general") == "general"

    assert [e.value for e in ThinkingEffort.ordered()] == ["low", "medium", "high"]
    assert ThinkingEffort.LOW.to_llm_strategy(include_media=True) == "cost_efficient"
    assert ThinkingEffort.MEDIUM.to_llm_strategy(include_media=True) == "multimodal"
    assert ThinkingEffort.MEDIUM.to_llm_strategy(include_media=False) == "cost_efficient"
    assert ThinkingEffort.HIGH.to_llm_strategy(include_media=False) == "quality"
    assert ThinkingEffort.from_llm_strategy("cost_efficient") == "low"
    assert ThinkingEffort.from_llm_strategy("quality") == "high"
    assert ThinkingEffort.from_llm_strategy("multimodal") == "medium"


def test_social_analysis_catalog_exposes_honest_vk_tg_max_capabilities():
    catalog = social_analysis_catalog()
    platforms = {p["key"]: p for p in catalog["platforms"]}
    assert set(platforms) == {"vk", "telegram", "max"}
    assert "недоступ" in platforms["max"]["summary"].lower()

    flat_items = {item["value"]: item for group in catalog["groups"] for item in group["items"]}
    # Telegram lacks engagement/demographics analytics vs VK
    assert "vk" in flat_items["engagement"]["platforms"]
    assert "telegram" not in flat_items["engagement"]["platforms"]
    assert flat_items["engagement"]["vk_only"] is True
    assert {"vk", "telegram"} <= set(flat_items["sentiment"]["platforms"])


def test_select_models_for_scenario_filters_prioritizes_and_explains_limitations():
    text_only = _model_entry(1, "Text Fast", "openai/text-fast", caps=["text"], use_count=50)
    image_only = _model_entry(2, "Photo Only", "openai/gpt-vision", caps=["text", "image"], use_count=10)
    full_media = _model_entry(3, "Omni Pro", "google/gemini-2.5", caps=["text", "image", "video"], source="personal")
    classifier = _model_entry(4, "Guard", "meta/llama-guard-4", caps=["text", "image"])
    dead = _model_entry(5, "Broken", "vendor/dead", caps=["text", "image"], use_count=4, fail_count=4)

    # 1. With media ON: prioritizes tier 3 over tier 2, hides classifier/dead, clears limitation
    sel_media = select_models_for_scenario(
        [text_only, image_only, full_media, classifier, dead],
        include_media=True,
    )
    ids = [m["id"] for m in sel_media["models"]]
    assert ids == [3, 2], "only media-capable non-classifier models appear when media-capable exist"
    assert sel_media["recommended_model_id"] == 3
    assert sel_media["limitation_note"] is None

    # 2. Selecting text-only model with media ON substitutes best media model & emits note
    sub = select_models_for_scenario(
        [text_only, image_only, full_media],
        include_media=True,
        selected_model_id=1,
    )
    assert sub["substituted"] is True
    assert sub["effective_model_id"] == 3
    assert "заменена на" in (sub["limitation_note"] or "")

    # 3. Tier-2 image-only model warns video is skipped
    partial = select_models_for_scenario(
        [text_only, image_only],
        include_media=True,
        selected_model_id=2,
    )
    assert partial["substituted"] is False
    assert "не поддерживает видео" in (partial["limitation_note"] or "")

    # 4. Only text model available with media ON falls back to text model with clear warning
    fallback_text = select_models_for_scenario([text_only], include_media=True)
    assert fallback_text["effective_model_id"] == 1
    assert "Нет моделей с поддержкой медиафайлов" in (fallback_text["limitation_note"] or "")

    # 5. Media OFF includes all text-capable models (ordered by balance/default) with no warning
    sel_text = select_models_for_scenario([text_only, image_only], include_media=False)
    assert [m["id"] for m in sel_text["models"]] == [1, 2]
    assert sel_text["limitation_note"] is None

    assert resolve_single_model_ids(full_media, include_media=True) == (3, 3, 3)
    assert resolve_single_model_ids(image_only, include_media=True) == (2, 2, None)
    assert resolve_single_model_ids(full_media, include_media=False) == (3, None, None)


@pytest.mark.asyncio
async def test_compose_scenario_prompt_all_types_llm_and_fallback(monkeypatch):
    # Deterministic prompts vary by task_type and embed options + effort without {text} boilerplate
    mail_prompt = build_deterministic_prompt(
        name="Триаж почты",
        description="Срочные жалобы клиентов",
        task_type="mail",
        user_prompt="Сгруппируй по срочности",
        include_media=False,
        thinking_effort="high",
    )
    assert "переписки" in mail_prompt.lower()
    assert "{text}" not in mail_prompt
    assert "только текстовое" in mail_prompt
    assert "глубокий разбор" in mail_prompt.lower()

    social_prompt = build_deterministic_prompt(
        name="Отзывы",
        description=None,
        task_type="social",
        analysis_types=["sentiment", "keywords"],
        include_media=True,
        thinking_effort="low",
    )
    assert "социальных сетях" in social_prompt.lower()
    assert "{text}" not in social_prompt
    assert "кратко" in social_prompt.lower()

    # Custom prompt (clean text or with variables) is preserved verbatim without invoking LLM
    called = False

    async def _boom(*args, **kwargs):
        nonlocal called
        called = True
        return {"content": "should not run"}

    monkeypatch.setattr("app.services.ai.llm_client.chat_with_fallback", _boom)
    preserved, used_llm = await compose_scenario_prompt(
        name="Свой",
        description=None,
        task_type="general",
        user_prompt="Свой промпт без скобок",
        use_llm=True,
    )
    assert preserved == "Свой промпт без скобок"
    assert used_llm is False and called is False

    # LLM path synthesizes clean text-only prompt when user_prompt is empty and falls back cleanly on error
    captured: dict = {}

    async def _fake_chat(messages, **kwargs):
        captured["messages"] = messages
        captured["kwargs"] = kwargs
        return {"content": "Проверь входящие договоры и выдели риски."}

    monkeypatch.setattr("app.services.ai.llm_client.chat_with_fallback", _fake_chat)
    composed, used_llm = await compose_scenario_prompt(
        name="Аудит договоров",
        description="Финансовые и юридические риски",
        task_type="documents",
        user_prompt="",
        include_media=False,
        thinking_effort="high",
        use_llm=True,
    )
    assert used_llm is True
    assert "Проверь входящие договоры" in composed
    assert "Финансовые и юридические риски" in captured["messages"][1]["content"]

    async def _fail_chat(*args, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr("app.services.ai.llm_client.chat_with_fallback", _fail_chat)
    fallback, used_llm2 = await compose_scenario_prompt(
        name="Общий",
        description="Резюме",
        task_type="general",
        user_prompt="",
        use_llm=True,
    )
    assert used_llm2 is False and "Резюме" in fallback


@pytest.mark.asyncio
async def test_prompt_builder_effort_and_analyzer_media_skip_and_single_model_reuse(monkeypatch):
    sc_low = SimpleNamespace(thinking_effort="low")
    sc_high = SimpleNamespace(thinking_effort="high")
    sc_med = SimpleNamespace(thinking_effort="medium")
    assert "кратко" in PromptBuilder._with_thinking_effort("База", sc_low).lower()
    assert "глубокий" in PromptBuilder._with_thinking_effort("База", sc_high).lower()
    assert PromptBuilder._with_thinking_effort("База", sc_med) == "База"

    assert AIAnalyzer._scenario_allows_media(SimpleNamespace(content_types=["text"])) is False
    assert AIAnalyzer._scenario_allows_media(SimpleNamespace(content_types=["posts"])) is False
    assert AIAnalyzer._scenario_allows_media(SimpleNamespace(content_types=["text", "image"])) is True
    assert AIAnalyzer._scenario_allows_media(SimpleNamespace(content_types=[])) is True

    omni_model = SimpleNamespace(id=77, model_id="google/gemini-2.5", name="Gemini", use_count=5, fail_count=0)

    class _FakeScope:
        async def models(self, *, capabilities, model_id=None):
            return [omni_model]

    monkeypatch.setattr("app.services.ai.catalog_reads.current_catalog_reads", lambda: _FakeScope())
    sc_single = SimpleNamespace(
        text_llm_model_id=77, image_llm_model_id=None, video_llm_model_id=None, llm_strategy="balanced"
    )
    img_model = await AIAnalyzer()._get_llm_model(sc_single, MediaType.IMAGE)
    vid_model = await AIAnalyzer()._get_llm_model(sc_single, MediaType.VIDEO)
    assert img_model is omni_model
    assert vid_model is omni_model


@pytest.mark.tenancy
@pytest.mark.asyncio
async def test_agent_tools_models_match_create_update_clone_and_prompts():
    prompt = await agent_runtime.build_system_prompt()
    assert "[[options:" in SCENARIO_SECTION
    assert "scenario_models" in prompt and "scenario_match" in prompt
    assert "MAX" in SCENARIO_SECTION and "Telegram" in SCENARIO_SECTION
    assert "scenario_match" in TASK_SECTION and "scenario_clone" in TASK_SECTION

    created_ids: list[int] = []
    provider = None
    user = tenant_id = None
    try:
        async with await _client() as client:
            user, tenant_id = await _register(client, "T66Tools")
            with tenant_scope(bypass=True):
                provider = await LLMProvider.objects.create(
                    uid=_name("t66prov"),
                    name="T66ToolProv",
                    api_format="openai",
                    base_url="https://api.t66tools.test/v1",
                    is_active=True,
                    owner_user_id=user.id,
                )
                text_m = await LLMModel.objects.create(
                    provider_id=provider.id,
                    name="Tool Text",
                    model_id="t66/tool-text",
                    model_type="text",
                    is_active=True,
                    use_count=10,
                    owner_user_id=user.id,
                )
                vision_m = await LLMModel.objects.create(
                    provider_id=provider.id,
                    name="Tool Vision",
                    model_id="t66/tool-vision",
                    model_type="text,image",
                    is_active=True,
                    use_count=10,
                    owner_user_id=user.id,
                )
            with (
                tenant_scope(tenant_id),
                permission_scope(user, member_grants=workspace_grants("owner")),
                catalog_execution_scope(user.id),
            ):
                mod_info = await tools.scenario_models(include_media=True)
                assert mod_info["recommended_model_id"] == vision_m.id
                assert "не поддерживает видео" in (mod_info["limitation_note"] or "")

                res_mail = await tools.scenario_create(
                    name=_name("agent-mail"),
                    task_type="mail",
                    description="Разбор срочных писем",
                    include_media=False,
                    thinking_effort="high",
                    llm_model_id=text_m.id,
                )
                assert res_mail["status"] == "created"
                mail_id = res_mail["scenario"]["id"]
                created_ids.append(mail_id)
                assert res_mail["scenario"]["task_type"] == "mail"
                assert res_mail["scenario"]["thinking_effort"] == "high"
                assert res_mail["scenario"]["include_media"] is False

                # scenario_match finds the matching mail scenario
                match = await tools.scenario_match(goal="разбор срочных писем", task_type="mail")
                assert any(m["id"] == mail_id for m in match["matches"])

                # scenario_update allows new fields, blocks removed fields, and locks task_type after creation
                blocked = await tools.scenario_update(mail_id, {"max_tokens": 500})
                assert "max_tokens" in blocked["error"]
                immutable = await tools.scenario_update(mail_id, {"task_type": "documents"})
                assert "нельзя изменить" in immutable["error"].lower()
                upd = await tools.scenario_update(
                    mail_id,
                    {
                        "thinking_effort": "low",
                        "include_media": True,
                        "llm_model_id": text_m.id,
                    },
                )
                assert upd["status"] == "updated"
                assert upd["scenario"]["task_type"] == "mail"
                assert upd["scenario"]["thinking_effort"] == "low"
                assert upd["scenario"]["llm_model_id"] == vision_m.id  # substituted for media

                # scenario_clone allows overriding task_type on the NEW copy while keeping original intact
                cloned = await tools.scenario_clone(mail_id, _name("cloned-doc"), {"task_type": "documents"})
                assert cloned["status"] == "cloned"
                created_ids.append(cloned["scenario"]["id"])
                assert cloned["scenario"]["task_type"] == "documents"
                assert cloned["scenario"]["thinking_effort"] == "low"

                listed = await tools.scenario_list(task_type="documents")
                assert any(s["id"] == cloned["scenario"]["id"] for s in listed)
    finally:
        with operator_permission_scope(), tenant_scope(bypass=True):
            for sid in created_ids:
                await AgentScenario.objects.filter(id=sid).delete()
            if provider is not None and user is not None:
                with catalog_execution_scope(user.id):
                    await LLMModel.objects.filter(provider_id=provider.id).delete()
                    await LLMProvider.objects.filter(id=provider.id).delete()
                async with async_session_maker() as session, session.begin():
                    await session.execute(delete(LLMCatalog).where(LLMCatalog.owner_user_id == user.id))
        if user is not None:
            await _drop(user, tenant_id)


@pytest.mark.tenancy
@pytest.mark.asyncio
async def test_web_flat_grouping_usage_panel_duplicate_and_task_prefill(monkeypatch):
    from app.api.v2 import tasks as tasks_v2
    from app.web import task_editor

    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    owner = other = viewer = None
    owner_tid = other_tid = None
    sc_social_id = sc_mail_id = clone_id = foreign_sc_id = task_id = None
    try:
        async with await _client() as c_other:
            other, other_tid = await _register(c_other, "T66Other")
            with tenant_scope(other_tid), permission_scope(other, member_grants=workspace_grants("owner")):
                foreign_sc = await AgentScenario.objects.create(
                    tenant_id=other_tid, name=_name("foreign"), task_type="mail", is_active=True
                )
                foreign_sc_id = foreign_sc.id

        async with await _client() as client:
            owner, owner_tid = await _register(client, "T66Web")
            viewer = await _invitee("T66Viewer", WorkspaceRoleType.VIEWER, owner_tid, "secret-password-1")

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                sc_social = await AgentScenario.objects.create(
                    tenant_id=owner_tid,
                    name=_name("soc"),
                    description="Соцсети бренда",
                    task_type="social",
                    thinking_effort="medium",
                    content_types=["text", "image", "video"],
                    analysis_types=["sentiment"],
                    base_prompt="Соц {text}",
                    is_active=True,
                )
                sc_mail = await AgentScenario.objects.create(
                    tenant_id=owner_tid,
                    name=_name("mail"),
                    description="Почта VIP",
                    task_type="mail",
                    thinking_effort="high",
                    content_types=["text"],
                    base_prompt="Почта {text}",
                    is_active=True,
                )
                sc_social_id, sc_mail_id = sc_social.id, sc_mail.id

                # Attach an active canonical task referencing sc_social_id
                with permission_scope(owner, member_grants=workspace_grants("owner")):
                    task = await tasks_v2.create_task(WorkTaskCreate(title="Живая задача со сценарием"))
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
                                    "scenario_id": sc_social_id,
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

            # 1. Flat task-type grouping on /scenarios
            list_page = await client.get("/scenarios")
            assert list_page.status_code == 200
            assert "Мониторинг соцсетей" in list_page.text
            assert "Почта и переписка" in list_page.text
            assert list_page.text.index("Мониторинг соцсетей") < list_page.text.index("Почта и переписка")

            # 2. Active linked task renders usage sidebar, panel-right toggle, and Create Task modal trigger
            detail = await client.get(f"/scenarios/{sc_social_id}")
            assert detail.status_code == 200
            assert 'id="scenario-usage-panel"' in detail.text
            assert "Использование сценария" in detail.text
            assert "Живая задача со сценарием" in detail.text
            assert f'href="/web/tasks/new?scenario_id={sc_social_id}"' in detail.text
            assert "data-unified-task-editor" in detail.text

            # 3. Closed canonical task disappears from Использование сценария
            async with async_session_maker() as session, session.begin():
                await session.execute(
                    update(Task)
                    .where(Task.id == task_id, Task.tenant_id == owner_tid)
                    .values(status="done", completed_at=datetime.now(timezone.utc))
                )
            detail_closed = await client.get(f"/scenarios/{sc_social_id}")
            assert 'id="scenario-usage-panel"' not in detail_closed.text

            # 4. Duplicate saved scenario opens unsaved draft (no DB row until submitted)
            csrf = CSRF_RE.search(detail_closed.text).group(1)
            dup_resp = await client.post(f"/scenarios/{sc_mail_id}/duplicate", data={"_csrf": csrf})
            assert dup_resp.status_code == 200
            assert f"{sc_mail.name} (копия 1)" in dup_resp.text
            assert "data-duplicate-draft-banner" in dup_resp.text
            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                assert (
                    await AgentScenario.objects.filter(tenant_id=owner_tid, name=f"{sc_mail.name} (копия 1)").first()
                    is None
                )

            # Saving the draft creates the numbered copy in same workspace
            draft_csrf = CSRF_RE.search(dup_resp.text).group(1)
            save_copy = await client.post(
                "/scenarios/new",
                data={
                    "_csrf": draft_csrf,
                    "name": f"{sc_mail.name} (копия 1)",
                    "description": sc_mail.description or "",
                    "task_type": "mail",
                    "thinking_effort": "high",
                    "include_media_present": "1",
                    "is_active": "on",
                    "base_prompt": "Разбор VIP писем",
                },
            )
            assert save_copy.status_code == 200
            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                copy_row = await AgentScenario.objects.filter(
                    tenant_id=owner_tid, name=f"{sc_mail.name} (копия 1)"
                ).first()
                assert copy_row is not None
                clone_id = copy_row.id
                assert copy_row.task_type == "mail"
                assert copy_row.thinking_effort == "high"
                assert copy_row.is_default is False

            # Foreign workspace duplicate refuses cleanly
            bad_dup = await client.post(f"/scenarios/{foreign_sc_id}/duplicate", data={"_csrf": csrf})
            assert bad_dup.status_code == 200
            with operator_permission_scope(), tenant_scope(bypass=True):
                assert await AgentScenario.objects.filter(tenant_id=other_tid).count() == 1

            # 5. Task editor prefill & scenario_descriptions
            task_new = await client.get(f"/tasks/new?scenario_id={sc_mail_id}")
            assert task_new.status_code == 200
            assert f'data-prefilled-scenario="{sc_mail_id}"' in task_new.text
            assert "Почта VIP" in task_new.text

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                opts = await task_editor.editor_options()
            assert opts["scenario_descriptions"].get(str(sc_mail_id)) == "Почта VIP"
            assert opts["scenario_task_types"].get(str(sc_mail_id)) == "mail"

            # VIEWER cannot duplicate
            async with await _client() as vc:
                await _login(vc, viewer.username)
                v_page = await vc.get(f"/scenarios/{sc_mail_id}")
                v_csrf = CSRF_RE.search(v_page.text).group(1)
                v_dup = await vc.post(f"/scenarios/{sc_mail_id}/duplicate", data={"_csrf": v_csrf})
                assert v_dup.status_code == 403
    finally:
        with operator_permission_scope(), tenant_scope(bypass=True):
            for sid in (sc_social_id, sc_mail_id, clone_id, foreign_sc_id):
                if sid:
                    await AgentScenario.objects.filter(id=sid).delete()
        await _drop(viewer, owner_tid)
        await _drop(other, other_tid)
        await _drop(owner, owner_tid)


@pytest.mark.tenancy
@pytest.mark.asyncio
async def test_chat_scenario_context_resolution_and_draft_context_handoff(monkeypatch):
    from app.services.knowledge.workspace import resolve_context

    owner = other = None
    owner_tid = other_tid = sc_id = None
    captured_prompts: list[str] = []

    async def _fake_handle_web(text: str, **kwargs):
        captured_prompts.append(text)
        return "Помог составить сценарий"

    monkeypatch.setattr("app.agent.runtime.handle_web_message", _fake_handle_web)

    try:
        async with await _client() as c_other:
            other, other_tid = await _register(c_other, "T66CtxOther")

        async with await _client() as client:
            owner, owner_tid = await _register(client, "T66CtxOwn")
            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                sc = await AgentScenario.objects.create(
                    tenant_id=owner_tid,
                    name="Контекстный сценарий",
                    description="Анализ обращений",
                    task_type="mail",
                    thinking_effort="high",
                    content_types=["text"],
                    base_prompt="Разбери {text}",
                    is_active=True,
                )
                sc_id = sc.id

            with tenant_scope(owner_tid), permission_scope(owner, member_grants=workspace_grants("owner")):
                resolved = await resolve_context("scenario", str(sc_id), "cloud")
                assert resolved["context_type"] == "scenario"
                assert resolved["title"] == "Контекстный сценарий"
                assert "Глубина размышлений: Глубокий" in resolved["excerpt"]

                with pytest.raises(HTTPException) as exc_boundary:
                    await resolve_context("scenario", str(sc_id), "local_only")
                assert exc_boundary.value.status_code == 404

            with tenant_scope(other_tid), permission_scope(other, member_grants=workspace_grants("owner")):
                with pytest.raises(HTTPException) as exc_foreign:
                    await resolve_context("scenario", str(sc_id), "cloud")
                assert exc_foreign.value.status_code == 404

            chat_page = await client.get("/chat")
            csrf = CSRF_RE.search(chat_page.text).group(1)
            ajax = await client.post(
                "/chat",
                data={
                    "_csrf": csrf,
                    "text": "Предложи название",
                    "draft_context": "Тип задачи: Почта и переписка\nНазвание: Черновик писем",
                },
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            assert ajax.status_code == 200
            assert captured_prompts
            assert "[Черновик сценария со страницы" in captured_prompts[-1]
            assert "Черновик писем" in captured_prompts[-1]

            # Slash commands bypass draft_context wrapping
            slash = await client.post(
                "/chat",
                data={
                    "_csrf": csrf,
                    "text": "/help",
                    "draft_context": "Название: Не должно попасть",
                },
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            assert slash.status_code == 200
            assert captured_prompts[-1] == "/help"
    finally:
        with operator_permission_scope(), tenant_scope(bypass=True):
            if sc_id:
                await AgentScenario.objects.filter(id=sc_id).delete()
        await _drop(other, other_tid)
        await _drop(owner, owner_tid)
