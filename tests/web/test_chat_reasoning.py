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
