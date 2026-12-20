"""Model and effort are validated as one workspace preference."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models.managers.tenant_manager import tenants
from app.services.ai import personal_catalog
from app.web import chat


@pytest.mark.asyncio
async def test_chat_reasoning_selection(monkeypatch):
    state = SimpleNamespace(
        web_user=SimpleNamespace(id=2),
        tenant_id=1,
        web_perms=SimpleNamespace(can_manage_workspace=lambda tid: tid == 1),
    )
    model = SimpleNamespace(id=7, provider=SimpleNamespace(api_format="openai"), reasoning_efforts="low,high")
    validate = AsyncMock(return_value=model)
    update = AsyncMock()
    monkeypatch.setattr(chat, "ensure_csrf", lambda *a: True)
    monkeypatch.setattr(chat, "add_flash", lambda *a: None)
    monkeypatch.setattr(personal_catalog, "validate_chat_model", validate)
    monkeypatch.setattr(tenants, "update_by_id", update)
    request = SimpleNamespace(state=state)

    async def choose(value):
        return await chat.chat_model_update(request, conversation="task:8", embedded="1", model_id=value, token="test")

    await choose("7:medium")
    update.assert_not_awaited()
    result = await choose("7:high")
    assert result.headers["location"] == "/chat?conversation=task%3A8&embedded=1"
    update.assert_awaited_once_with(1, agent_model_id=7, agent_reasoning_effort="high")
    model.provider.api_format = "anthropic"
    await choose("7:high")
    assert update.await_count == 1
    validate.return_value = None
    await choose("")
    update.assert_awaited_with(1, agent_model_id=None, agent_reasoning_effort=None)


def test_attachment_policy_propagates_current_effort_to_picker():
    from app.services.chat_attachments import WorkspaceAttachmentPolicy

    request = SimpleNamespace(
        state=SimpleNamespace(tenant=SimpleNamespace(agent_model_id=11, agent_reasoning_effort="high"))
    )
    policy = WorkspaceAttachmentPolicy(tenant_id=1, user_id=2, model_id=11).to_public_dict()
    ctx = chat._chat_model_context(request, policy, [{"id": 11, "efforts": {"high": "Высокая"}, "analyze": ["text"]}])
    assert ctx["id"] == 11 and ctx["effort_label"] == "Высокая"


@pytest.mark.asyncio
async def test_models_settings_validate_and_clear_chat_effort(monkeypatch):
    from app.web import settings

    model = SimpleNamespace(id=7, provider_format="openai", reasoning_efforts="low,high")
    state = SimpleNamespace(web_user=SimpleNamespace(id=2), tenant=SimpleNamespace(agent_model_id=7))
    request = SimpleNamespace(state=state)
    update = AsyncMock()
    validate = AsyncMock(return_value=model)
    monkeypatch.setattr(settings, "action_tenant_id", lambda *args: 1)
    monkeypatch.setattr(settings, "_guard_workspace_settings", lambda *args: None)
    monkeypatch.setattr(settings, "ensure_csrf", lambda *args: True)
    monkeypatch.setattr(settings, "add_flash", lambda *args: None)
    monkeypatch.setattr(tenants, "get", AsyncMock(return_value=state.tenant))
    monkeypatch.setattr(tenants, "update_by_id", update)
    monkeypatch.setattr(personal_catalog, "validate_chat_model", validate)

    async def save(model_id, effort):
        return await settings.agent_settings_update(
            request,
            agent_model_id=model_id,
            agent_reasoning_effort=effort,
            agent_max_tokens="",
            agent_temperature="",
            agent_system_prompt="",
        )

    await save("7", "max")
    update.assert_not_awaited()
    result = await save("7", "high")
    assert result.headers["location"].endswith("?tab=models")
    assert update.await_args.kwargs["agent_reasoning_effort"] == "high"
    validate.return_value = None
    await save("", "")
    assert update.await_args.kwargs["agent_model_id"] is None
    assert update.await_args.kwargs["agent_reasoning_effort"] is None


@pytest.mark.asyncio
async def test_chat_reasoning_switches_between_two_models(monkeypatch):
    """Selecting a reasoning effort on a second model switches both model and effort."""
    state = SimpleNamespace(
        web_user=SimpleNamespace(id=2),
        tenant_id=1,
        web_perms=SimpleNamespace(can_manage_workspace=lambda tid: tid == 1),
    )
    first_model = SimpleNamespace(
        id=10, provider=SimpleNamespace(api_format="openai"), reasoning_efforts="none,low,high,max"
    )
    second_model = SimpleNamespace(id=20, provider=SimpleNamespace(api_format="openai"), reasoning_efforts="low,high")
    catalog = {10: first_model, 20: second_model}

    async def fake_validate(*, user_id, tenant_id, model_id):
        if model_id is None:
            return None
        if model_id not in catalog:
            raise ValueError("Missing model")
        return catalog[model_id]

    update = AsyncMock()
    monkeypatch.setattr(chat, "ensure_csrf", lambda *a: True)
    monkeypatch.setattr(chat, "add_flash", lambda *a: None)
    monkeypatch.setattr(personal_catalog, "validate_chat_model", fake_validate)
    monkeypatch.setattr(tenants, "update_by_id", update)
    request = SimpleNamespace(state=state)

    # First select model 20 directly, then switch to model 10 via its "high" reasoning level.
    await chat.chat_model_update(request, conversation="task:17", embedded="1", model_id="20:low", token="test")
    update.assert_awaited_with(1, agent_model_id=20, agent_reasoning_effort="low")

    result = await chat.chat_model_update(
        request, conversation="task:17", embedded="1", model_id="10:high", token="test"
    )
    assert result.headers["location"] == "/chat?conversation=task%3A17&embedded=1"
    update.assert_awaited_with(1, agent_model_id=10, agent_reasoning_effort="high")


def test_chat_model_context_prefers_explicit_selected_option_over_stale_policy():
    from app.services.chat_attachments import WorkspaceAttachmentPolicy

    request = SimpleNamespace(
        state=SimpleNamespace(tenant=SimpleNamespace(agent_model_id=10, agent_reasoning_effort="high"))
    )
    # Even if policy resolved to another fallback id, the picker context reflects the selected option.
    policy = WorkspaceAttachmentPolicy(
        tenant_id=1, user_id=2, model_id=20, model_display_name="Mercury 3"
    ).to_public_dict()
    options = [
        {
            "id": 10,
            "name": "DeepSeek 4.1 Flash",
            "efforts": {"none": "Без размышлений", "high": "Высокая"},
            "analyze": ["text", "image"],
        },
        {"id": 20, "name": "Mercury 3", "efforts": {}, "analyze": ["text"]},
    ]
    ctx = chat._chat_model_context(request, policy, options)
    assert ctx["id"] == 10
    assert ctx["label"] == "DeepSeek 4.1 Flash"
    assert ctx["effort"] == "high"
    assert ctx["effort_label"] == "Высокая"


@pytest.mark.parametrize(
    ("can_manage", "csrf_valid", "value", "status"),
    [(False, True, "7:high", 403), (True, False, "7:high", 403), (True, True, "7:max", 422)],
)
@pytest.mark.asyncio
async def test_chat_model_ajax_refusals_do_not_write(monkeypatch, can_manage, csrf_valid, value, status):
    state = SimpleNamespace(
        web_user=SimpleNamespace(id=2),
        tenant_id=1,
        web_perms=SimpleNamespace(can_manage_workspace=lambda tenant_id: tenant_id == 1 and can_manage),
    )
    request = SimpleNamespace(state=state, headers={"accept": "application/json"})
    update = AsyncMock()
    validate = AsyncMock(
        return_value=SimpleNamespace(id=7, provider=SimpleNamespace(api_format="openai"), reasoning_efforts="high")
    )
    flash = AsyncMock()
    monkeypatch.setattr(chat, "ensure_csrf", lambda *_: csrf_valid)
    monkeypatch.setattr(chat, "add_flash", flash)
    monkeypatch.setattr(tenants, "update_by_id", update)
    monkeypatch.setattr(personal_catalog, "validate_chat_model", validate)

    response = await chat.chat_model_update(request, conversation="main", embedded="", model_id=value, token="fixture")
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    assert "location" not in response.headers
    update.assert_not_awaited()
    flash.assert_not_called()
