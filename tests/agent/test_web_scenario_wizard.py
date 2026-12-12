"""Scenario wizard `/scenarios/new` and preview (docs/platform/API.md).

The wizard is the JSON-free way to create a scenario: the user ticks analysis
and content types, the scope is generated for them, and the preview shows the
final prompt before saving. These tests pin that contract.
"""

from __future__ import annotations

import json
import re

from tests.security.test_web_permissions import (  # noqa: F401 — shared web harness
    CSRF_RE,
    DENIED,
    AsyncClient,
    PlatformRoleType,
    Role,
    User,
    WorkspaceRoleType,
    _client,
    _csrf,
    _drop,
    _invitee,
    _login,
    _name,
    _register,
)


async def _scenario(tenant_id: int, name: str, **overrides) -> int:
    """Create a scenario owned by `tenant_id`, overriding any column by keyword."""
    from app.models import AgentScenario

    fields: dict = {"tenant_id": tenant_id, "name": name, "description": "created by tests", "is_active": True}
    fields.update(overrides)
    row = await AgentScenario.objects.create(**fields)
    return row.id


# ── reading the wizard ──────────────────────────────────────────────────────


async def test_wizard_is_three_steps_below_the_admin_role() -> None:
    """Single-page designer renders clean sections below ADMIN without preview or legacy clutter."""
    async with await _client() as client:
        user, tenant_id = await _register(client, "WizNew")
        try:
            page = await client.get("/scenarios/new")
            assert page.status_code == 200
            for label in ("Основное", "Что анализировать", "Промпт для агента", "Модель и глубина размышлений"):
                assert label in page.text
            assert "Предпросмотр итогового промпта" not in page.text, "preview stays hidden below admin"
            assert 'x-show="step === 3"' not in page.text
            assert "Поддерживаемые медиа" not in page.text
            assert "Модели LLM" not in page.text
            assert "Сценарий workspace по умолчанию" not in page.text
            assert "Лимит токенов ответа" not in page.text
            assert 'id="prompt-description"' not in page.text
            assert 'name="is_default"' not in page.text
            assert 'name="max_tokens"' not in page.text
            assert 'name="media_overrides_image"' not in page.text
            assert 'name="summary_prompt"' not in page.text
            assert 'name="task_type"' in page.text
            assert 'name="include_media"' in page.text
            assert 'name="thinking_effort"' in page.text
            assert 'name="llm_model_id"' in page.text
            assert 'name="analysis_types"' in page.text
            assert 'name="visual_scope_present"' in page.text
            assert 'id="scope-input"' not in page.text
            assert 'name="base_prompt"' in page.text
            assert "data-ask-agent-trigger" in page.text
            assert "Создать задачу" not in page.text, "unsaved scenario must not expose task creation button"
            assert "Дублировать" not in page.text, "unsaved scenario must not expose duplicate button"
        finally:
            await _drop(user, tenant_id)


async def test_platform_admin_does_not_gain_workspace_wizard_access() -> None:
    """Platform privilege does not replace a workspace membership grant."""
    member = None
    async with await _client() as client:
        user, tenant_id = await _register(client, "WizSuper")
        try:
            member = await _invitee("WizAdminViewer", WorkspaceRoleType.VIEWER, tenant_id, "secret-password-1")
            role = await Role.objects.get_by_codename(PlatformRoleType.ADMIN)
            assert role is not None, "the ADMIN platform role is seeded"
            await User.objects.filter(id=member.id).update(role_id=role.id)
            await _login(client, member.username)

            page = await client.get("/scenarios/new")
            assert page.status_code in (302, 403)
            assert 'id="sc-name"' not in page.text
        finally:
            await _drop(member, None)
            await _drop(user, tenant_id)


async def test_wizard_create_persists_scenario() -> None:
    from app.core.tenant_context import tenant_scope
    from app.models import AgentScenario

    async with await _client() as client:
        user, tenant_id = await _register(client, "WizCreate")
        try:
            page = await client.get("/scenarios/new")
            form = {
                "_csrf": CSRF_RE.search(page.text).group(1),
                "task_type": "social",
                "name": _name("wizard-created"),
                "include_media_present": "1",
                "include_media": "on",
                "analysis_types": ["sentiment", "keywords"],
                "thinking_effort": "medium",
                "base_prompt": "Проанализируй {text} из {platform}",
            }
            resp = await client.post("/scenarios/new", data=form)
            assert resp.status_code == 200
            assert "создан" in resp.text.lower()

            with tenant_scope(tenant_id):
                row = await AgentScenario.objects.filter(name=form["name"], tenant_id=tenant_id).first()
            assert row is not None
            assert row.task_type == "social"
            assert set(row.content_types) == {"text", "image", "video"}
            assert row.analysis_types == ["sentiment", "keywords"]
            # The scope was generated server-side: each selected type got its defaults.
            assert "sentiment" in row.scope
            assert "keywords" in row.scope
            assert "max_keywords" in row.scope["keywords"]
            assert row.base_prompt == "Проанализируй {text} из {platform}"
        finally:
            await _drop(user, tenant_id)


async def test_preview_returns_final_prompt_fragment() -> None:
    async with await _client() as client:
        user, tenant_id = await _register(client, "WizPrev")
        try:
            page = await client.get("/scenarios/new")
            csrf = CSRF_RE.search(page.text).group(1)
            form = {
                "name": "p",
                "content_types": ["posts"],
                "analysis_types": ["sentiment", "keywords"],
                "base_prompt": "Тональность из {platform}",
                "_csrf": csrf,
            }
            resp = await client.post("/scenarios/preview", data=form)
            assert resp.status_code == 200
            assert "analysis_title" in resp.text, "COMMON_FIELDS must show in the preview"
            assert "sentiment_score" in resp.text, "analysis-type schema must show in the preview"
            assert "Тональность из" in resp.text, "the base prompt must be visible"
        finally:
            await _drop(user, tenant_id)


async def test_edit_wizard_preserves_analysis_types_and_scope() -> None:
    from app.core.tenant_context import tenant_scope
    from app.models import AgentScenario

    async with await _client() as client:
        user, tenant_id = await _register(client, "WizEdit")
        scenario_id = await _scenario(
            tenant_id,
            _name("keep"),
            analysis_types=["sentiment"],
            content_types=["posts"],
            scope={"sentiment": {"categories": ["Позитивный", "Негативный"]}, "brand": "Acme"},
        )
        try:
            page = await client.get(f"/scenarios/{scenario_id}")
            form = {"_csrf": CSRF_RE.search(page.text).group(1), "name": _name("keep"), "task_type": "social"}
            for m in re.finditer(r'<textarea[^>]*name="([a-z_0-9]+)"[^>]*>(.*?)</textarea>', page.text, re.S):
                form[m.group(1)] = m.group(2).strip()
            form["include_media_present"] = "1"
            form["analysis_types"] = "sentiment"
            form["is_active"] = "on"

            resp = await client.post(f"/scenarios/{scenario_id}", data=form)
            assert resp.status_code == 200
            assert "сохран" in resp.text.lower()

            with tenant_scope(tenant_id):
                row = await AgentScenario.objects.get(id=scenario_id, tenant_id=tenant_id)
            assert row.analysis_types == ["sentiment"], "analysis types must survive an edit"
            assert row.content_types == ["text"], "unchecked include_media stores text-only"
            assert "sentiment" in (row.scope or {}), "analysis config must survive an edit"
            assert (row.scope or {}).get("brand") == "Acme", "custom scope keys must survive an edit"
            assert row.is_active is True
        finally:
            await _drop(user, tenant_id)


async def test_wizard_requires_create_permission() -> None:
    owner = member = None
    tenant_id = None
    try:
        async with await _client() as c:
            owner, tenant_id = await _register(c, "WizOwner")
            member = await _invitee("WizViewer", WorkspaceRoleType.VIEWER, tenant_id, "secret-password-1")

        async with await _client() as m:
            await _login(m, member.username)
            # The create page is gated: a viewer must not get the form.
            page = await m.get("/scenarios/new")
            assert 'id="sc-name"' not in page.text

            form = {"name": "sneaky", "analysis_types": ["sentiment"], "_csrf": CSRF_RE.search(page.text).group(1)}
            resp = await m.post("/scenarios/new", data=form)

            from app.core.tenant_context import tenant_scope
            from app.models import AgentScenario

            with tenant_scope(tenant_id):
                assert await AgentScenario.objects.filter(name="sneaky").count() == 0
    finally:
        await _drop(member, tenant_id)
        await _drop(owner, tenant_id)


async def test_wizard_create_composes_prompt_when_omitted_even_without_llm() -> None:
    """Omitting base_prompt synthesizes a usable {text} prompt at save time without blocking."""
    from app.core.tenant_context import tenant_scope
    from app.models import AgentScenario

    async with await _client() as client:
        user, tenant_id = await _register(client, "WizAutoPrompt")
        try:
            page = await client.get("/scenarios/new")
            form = {
                "_csrf": CSRF_RE.search(page.text).group(1),
                "task_type": "documents",
                "name": _name("contract-review"),
                "description": "Проверка рисков в договорах поставки",
                "include_media_present": "1",
                "thinking_effort": "high",
                "is_active": "on",
            }
            resp = await client.post("/scenarios/new", data=form)
            assert resp.status_code == 200
            assert "создан" in resp.text.lower()

            with tenant_scope(tenant_id):
                row = await AgentScenario.objects.filter(name=form["name"], tenant_id=tenant_id).first()
            assert row is not None
            assert row.task_type == "documents"
            assert row.thinking_effort == "high"
            assert row.content_types == ["text"]
            assert "contract-review" in (row.base_prompt or "")
            assert "{text}" not in (row.base_prompt or "")
            from app.services.ai.prompts import PromptBuilder
            from app.types import MediaType

            runtime_prompt = PromptBuilder.get_prompt(
                MediaType.TEXT, scenario=row, text="Текст договора №7", platform_name="", source_type="doc", stats={}
            )
            assert "Текст договора №7" in runtime_prompt
            assert row.is_default is False
            assert row.max_tokens is None
        finally:
            await _drop(user, tenant_id)


async def test_legacy_suggest_prompt_endpoint_is_removed() -> None:
    """The standalone suggest-prompt route was removed when prompt synthesis moved to save time."""
    async with await _client() as client:
        user, tenant_id = await _register(client, "WizSuggestGone")
        try:
            page = await client.get("/scenarios/new")
            csrf = CSRF_RE.search(page.text).group(1)
            resp = await client.post(
                "/scenarios/suggest-prompt",
                data={"description": "следить за брендом", "_csrf": csrf},
            )
            assert resp.status_code in (404, 405, 422)
        finally:
            await _drop(user, tenant_id)


async def test_wizard_starts_from_remembered_preferences() -> None:
    """A second scenario opens with the choices the owner already made.

    The brand list is the thing re-typed every time; it comes from
    `agent_memory(scope=scenario_prefs)`, which the chat tools and the wizard's
    own save write. `preferred_analyze_type` was removed: grouping is now a
    query-time parameter (`group_by` + `time_breakdown`), not a scenario property.
    """
    from app.core.tenant_context import tenant_scope
    from app.services.ai import scenario_prefs

    async with await _client() as client:
        user, tenant_id = await _register(client, "WizPrefs")
        try:
            with tenant_scope(tenant_id):
                await scenario_prefs.remember(actor_user_id=user.id, is_owner=True, brands=["Fanta"])

            page = await client.get("/scenarios/new")
            assert page.status_code == 200
            assert "Fanta" in page.text, "the remembered brand list must be pre-filled"
        finally:
            with tenant_scope(bypass=True):
                from app.models.managers.agent_memory_manager import agent_memory

                await agent_memory.filter(scope=scenario_prefs.SCOPE).delete()
            await _drop(user, tenant_id)
