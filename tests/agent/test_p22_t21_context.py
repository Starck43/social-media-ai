"""Model attempts and tenant-scoped transcript snapshots."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.agent.context import ContextOverflow, fit_context
from app.agent.runtime import _llm_error_reply
from app.core.config import settings
from app.models.managers.agent_message_manager import agent_messages
from app.models.managers.agent_session_manager import agent_sessions
from app.services.ai import llm_client as llm
from app.services.chat_attachments import build_turn_user_message_content
from tests.planner.test_p22_t01_task_identity_db import actor, task_world  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

SYSTEM = {"role": "system", "content": "instructions"}
USER = {"role": "user", "content": "now"}
CALL = {"role": "assistant", "tool_calls": [{"id": "a", "function": {"name": "read", "arguments": "{}"}}]}
RESULT = {"role": "tool", "tool_call_id": "a", "content": "r" * 3000}


def test_complete_round_and_active_payload():
    model = SimpleNamespace(context_window_tokens=1800)
    history = [SYSTEM, {"role": "user", "content": "earlier"}, CALL, RESULT, USER]
    fitted = fit_context(history, [], model, 300)
    assert fitted[0] == SYSTEM and fitted[-1] == USER and "earlier" in fitted[1]["content"]
    assert CALL not in fitted and RESULT not in fitted
    assert fit_context(history, [], model, 300) == fitted
    assert len(history) == 5
    with pytest.raises(ContextOverflow) as exc:
        fit_context(history + [CALL, RESULT], [], model, 300)
    assert "окно контекста" in _llm_error_reply(exc.value)
    for payload, tools, reserve in [
        ([SYSTEM, USER], [{"description": "я" * 900}], 300),
        ([SYSTEM, USER], [], 1750),
        ([{"role": "system", "content": " " * 1800}, USER], [], 300),
        (
            [
                SYSTEM,
                {"role": "user", "content": build_turn_user_message_content("now", [{"extracted_text": "x" * 3000}])},
            ],
            [],
            300,
        ),
        (
            [
                SYSTEM,
                {
                    "role": "user",
                    "content": build_turn_user_message_content("now", [{"kind": "image", "base64_data": "AAAA"}]),
                },
            ],
            [],
            300,
        ),
    ]:
        with pytest.raises(ContextOverflow):
            fit_context(payload, tools, model, reserve)


@pytest.mark.asyncio
async def test_fallback_refits_before_client_creation(monkeypatch):
    models = [
        SimpleNamespace(id=i, model_id=str(i), context_window_tokens=n, provider=SimpleNamespace(name="test"))
        for i, n in enumerate([8000, 1600], 1)
    ]
    monkeypatch.setattr(llm, "_catalog_read_scope", lambda: None)
    monkeypatch.setattr(llm, "_llm_models", AsyncMock(return_value=models))
    monkeypatch.setattr(llm, "_allowed_model_types", AsyncMock(return_value=None))
    monkeypatch.setattr(llm, "_eligible_text_model", lambda *_: True)
    journal = AsyncMock()
    monkeypatch.setattr(llm, "journal_chat_attempt", journal)
    chat = AsyncMock(side_effect=[httpx.ReadTimeout("timeout"), {"content": "ok"}])
    create = Mock(return_value=SimpleNamespace(chat=chat))
    monkeypatch.setattr(llm.LLMClientFactory, "create", create)
    args = dict(preferred_model=models[0], accounting_purpose="agent_chat", max_tokens=300)
    messages = [SYSTEM, {"role": "user", "content": "old" * 1200}, USER]
    assert (await llm.chat_with_fallback(messages, **args))["content"] == "ok"
    assert chat.await_args_list[0].args[0] == messages
    assert chat.await_args_list[1].args[0][-1] == USER
    assert "excerpts" in chat.await_args_list[1].args[0][1]["content"]
    assert journal.await_count == 2
    monkeypatch.setattr(settings, "AGENT_CONTEXT_LIMIT", 1500)
    with pytest.raises(ContextOverflow):
        await llm.chat_with_fallback(messages + [CALL, RESULT], **args)
    assert create.call_count == chat.await_count == journal.await_count == 2


@pytest.mark.tenancy
@pytest.mark.asyncio
async def test_private_snapshot_and_concurrent_anchors(task_world, monkeypatch):  # noqa: F811
    require_isolated_schema()
    monkeypatch.setattr(settings, "AGENT_HISTORY_LIMIT", 2)
    with actor(task_world, 0):
        session = await agent_sessions.get_or_create(channel="web", chat_id=str(task_world.users[0].id))
        await session.save_state(
            {"summary": "forged", "checkpoint": 999999, "pending_confirmation": {"tool_call_id": "a"}}
        )
        old = await session.append("user", "old" + "x" * 500)
        await session.append("assistant", "answer")
        first = await session.append("user", "first")
        await session.append("assistant", "", tool_calls=[{"id": "a", "name": "read", "arguments": {}}])
        result = await session.append("tool", "result", tool_call_id="a")
        second = await session.append("user", "second")
        a, b, c = await asyncio.gather(*(session.history(through_id=x.id) for x in (first, result, second)))
        assert a[-1]["content"] == "first" and "second" not in str(a)
        assert [m["role"] for m in b] == ["user", "user", "assistant", "tool"]
        assert b[1]["content"] == "first" and b[2]["tool_calls"][0]["id"] == b[3]["tool_call_id"]
        assert c == await session.history() and "forged" not in str(c)
        assert str(c).count("first") == str(c).count("second") == 1
        assert session.pending_confirmation == {"tool_call_id": "a"}
        assert (await agent_messages.recent(session.id, 100))[0].content == old.content
        await agent_messages.filter(id=old.id).delete()
        assert "oldxxx" not in str(await session.history())
    with actor(task_world, 2, workspace=1):
        assert await session.history() == []
