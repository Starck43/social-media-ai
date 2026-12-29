"""End-to-end tests for task conversation delegation and confirmation cycle."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from app.agent.confirmation import make_pending_intent, pending_rejection
from app.agent.identity import RuntimeIdentity
from app.agent.quick_replies import split_quick_replies
from app.web import chat as web_chat


def test_task_chat_confirmation_intent_and_multiline_buttons():
    """Task conversations stage, validate, show details, and parse buttons after seed text."""
    now = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
    identity = RuntimeIdentity(
        tenant_id=7,
        user_id=10,
        user_role_id=None,
        membership_id=1,
        membership_role_id=None,
        workspace_role_codename="OWNER",
        channel="web",
        chat_id="10",
        external_user_id="10",
        ai_chat_enabled=True,
        is_owner=True,
        member_grants=frozenset(),
        user=NS(id=10),
    )
    task_session = NS(id=55, tenant_id=7, channel="web", chat_id="task:1:10", is_active=True)
    other_user_session = NS(id=56, tenant_id=7, channel="web", chat_id="task:1:99", is_active=True)
    spec = NS(
        name="work_task_edit",
        description="Edit work task",
        parameters={"type": "object"},
        handler=lambda **_: None,
        required_permission="scheduling.task.update",
        confirm=True,
    )

    intent = make_pending_intent(
        identity,
        task_session,
        spec,
        {"task_id": 1, "changes": {"title": "Дизайнеры Кирова"}},
        "call_task_1",
        now=now,
    )
    assert intent is not None
    assert pending_rejection(intent, identity, task_session, spec, now=now) is None
    assert make_pending_intent(identity, other_user_session, spec, {"task_id": 1}, "call_other", now=now) is None

    combined = (
        "Выполнено: задача №1 обновлена.\n\n"
        "Требуется подтверждение: сохранить черновик настроек задачи №1. Ответьте «да» или «нет»."
    )
    body, options = split_quick_replies(combined)
    assert "Выполнено: задача №1 обновлена." in body
    assert "Требуется подтверждение: сохранить черновик настроек задачи №1." in body
    assert options and options[0].startswith("Да, подтверждаю:")
    assert options[1:] == ["Покажи данные", "Отмена"]


@pytest.mark.asyncio
async def test_task_chat_full_confirmation_cycle_without_loop(monkeypatch):
    """Clicking confirm / details in task:1 sends clean verdicts, executes tools once, and keeps buttons."""
    from app.agent import runtime

    executed_calls: list[tuple[str, dict]] = []
    session_state: dict = {}
    transcript: list[NS] = []
    msg_seq = 0

    class _SessionStub:
        id = 55
        tenant_id = 7
        channel = "web"
        chat_id = "task:1:10"
        is_active = True

        @property
        def state(self):
            return session_state

        @state.setter
        def state(self, val):
            session_state.clear()
            session_state.update(val)

        async def append(self, role: str, content: str, tool_calls=None, tool_call_id=None):
            nonlocal msg_seq
            msg_seq += 1
            row = NS(
                id=msg_seq,
                role=role,
                content=content,
                tool_calls=tool_calls,
                tool_call_id=tool_call_id,
                created_at=datetime(2026, 12, 2, 8, msg_seq, tzinfo=timezone.utc),
            )
            transcript.append(row)
            return row

        async def touch(self):
            return None

    sess = _SessionStub()

    async def _fake_patch_state(_sid, updates):
        session_state.update(updates)
        return dict(session_state)

    async def _fake_consume_pending(_sid, expected):
        if session_state.get("pending_confirmation") != expected:
            return None
        session_state["pending_confirmation"] = None
        return dict(session_state)

    async def _fake_update_msg(row_id: int, *, content: str):
        for r in transcript:
            if r.id == row_id:
                r.content = content

    from app.models import AgentMessage, AgentSession
    from app.models.managers import agent_session_manager

    monkeypatch.setattr(agent_session_manager.agent_sessions, "patch_state", _fake_patch_state)
    monkeypatch.setattr(agent_session_manager.agent_sessions, "consume_pending_confirmation", _fake_consume_pending)
    monkeypatch.setattr(AgentMessage.objects, "update_by_id", _fake_update_msg)

    async def _fake_get_session(*, id: int):
        return sess if id == 55 else None

    monkeypatch.setattr(AgentSession.objects, "get", _fake_get_session)

    identity = RuntimeIdentity(
        tenant_id=7,
        user_id=10,
        user_role_id=None,
        membership_id=1,
        membership_role_id=None,
        workspace_role_codename="OWNER",
        channel="web",
        chat_id="10",
        external_user_id="10",
        ai_chat_enabled=True,
        is_owner=True,
        member_grants=frozenset({"scheduling.task.view", "scheduling.task.update"}),
        user=NS(id=10, is_active=True),
    )

    assert "work_task_edit" in runtime.TOOL_REGISTRY
    assert "work_task_editor_draft" in runtime.TOOL_REGISTRY

    async def _fake_call_tool(name: str, args: dict):
        executed_calls.append((name, dict(args)))
        return {
            "status": "updated",
            "task": {"name": "Дизайнеры Кирова (2 недели)"},
            "scenario": {"name": "Мониторинг упоминаний бренда"},
        }

    monkeypatch.setattr(runtime, "call_tool", _fake_call_tool)
    monkeypatch.setattr(
        runtime,
        "refresh_runtime_identity",
        lambda _id: pytest.AsyncMock(return_value=identity)() if hasattr(pytest, "AsyncMock") else _async_ret(identity),
    )

    async def _async_ret(val):
        return val

    monkeypatch.setattr(runtime, "refresh_runtime_identity", lambda _id: _async_ret(identity))
    monkeypatch.setattr(runtime, "_build_messages", lambda _s, _id, **kwargs: _async_ret([]))
    monkeypatch.setattr(runtime, "_record_usage", lambda _s, _u: _async_ret(None))
    monkeypatch.setattr(runtime, "has_permission_by_codename", lambda _u, _k: True)
    monkeypatch.setattr(runtime, "tool_specs_for", lambda _id: [])
    monkeypatch.setattr(runtime, "_cost_today", lambda: _async_ret(0.0))
    monkeypatch.setattr(runtime, "_spend_remaining", lambda: _async_ret(None))

    # Turn 1: model responds with lead-in text + calls work_task_edit -> stages step 1
    # Turn 3 (after confirm 1): model calls work_task_editor_draft -> stages step 2
    # Turn 5 (after confirm 2): model finishes cleanly with summary
    llm_responses = iter(
        [
            {
                "content": "Подбираю сценарий и обновляю задачу №1.",
                "usage": {},
                "tool_calls": [
                    {
                        "id": "c1",
                        "name": "work_task_edit",
                        "arguments": {"task_id": 1, "changes": {"title": "Дизайнеры Кирова (2 недели)"}},
                    }
                ],
            },
            {
                "content": "",
                "usage": {},
                "tool_calls": [
                    {
                        "id": "c2",
                        "name": "work_task_editor_draft",
                        "arguments": {"task_id": 1, "expected_version": 2, "fields": {"scenario_id": 5}},
                    }
                ],
            },
            {
                "content": "Готово: задача №1 переименована и сценарий сохранён в черновике.",
                "usage": {},
                "tool_calls": [],
            },
        ]
    )
    monkeypatch.setattr(runtime, "_chat", lambda *_a, **_kw: _async_ret(next(llm_responses)))

    # Simulate step 1: user message in task:1 (no confirmation pending yet)
    assert not await web_chat._confirmation_pending(sess.id)
    await sess.append("user", "[Разговор по задаче: #1 ...]\nдобавь сценарий Мониторинг")
    r1 = await runtime._run_tool_loop(sess, [], [], None, identity)
    assert "Требуется подтверждение:" in r1
    assert isinstance(session_state.get("pending_confirmation"), dict)

    # Reloaded transcript row must contain the staged confirmation and render buttons
    display1 = web_chat._display_transcript([m for m in transcript if m.role in {"user", "assistant"}])
    assert display1[-1]["options"] and display1[-1]["options"][0].startswith("Да, подтверждаю:")

    # Step 2: user clicks "Покажи данные" while pending_confirmation is True
    assert await web_chat._confirmation_pending(sess.id)
    pending = session_state["pending_confirmation"]
    assert runtime._pending_confirmation(sess) == pending
    # Simulate runtime receiving raw "Покажи данные" without task-topic prefix
    details_reply = await (lambda: _simulate_pending_step(runtime, sess, identity, "Покажи данные"))()
    assert "Дизайнеры Кирова" in details_reply
    assert isinstance(session_state.get("pending_confirmation"), dict)
    display_details = web_chat._display_transcript([m for m in transcript if m.role in {"user", "assistant"}])
    assert display_details[-1]["options"] and display_details[-1]["options"][0].startswith("Да, подтверждаю:")

    # Step 3: user clicks first confirm button -> web_chat._confirmation_pending is True -> no topic prefix
    assert await web_chat._confirmation_pending(sess.id)
    r2 = await _confirm_and_resume(runtime, sess, identity, display1[-1]["options"][0])
    assert executed_calls == [("work_task_edit", {"task_id": 1, "changes": {"title": "Дизайнеры Кирова (2 недели)"}})]
    assert "Требуется подтверждение:" in r2

    # Multi-line reply (Выполнено + Требуется подтверждение) must still produce buttons!
    body2, opts2 = split_quick_replies(r2)
    assert opts2 and opts2[0].startswith("Да, подтверждаю:")

    # Step 4: user clicks second confirm button -> work_task_editor_draft executes -> done!
    assert await web_chat._confirmation_pending(sess.id)
    r3 = await _confirm_and_resume(runtime, sess, identity, opts2[0])
    assert executed_calls == [
        ("work_task_edit", {"task_id": 1, "changes": {"title": "Дизайнеры Кирова (2 недели)"}}),
        ("work_task_editor_draft", {"task_id": 1, "expected_version": 2, "fields": {"scenario_id": 5}}),
    ]
    assert "сценарий сохранён в черновике" in r3
    assert session_state.get("pending_confirmation") is None


async def _simulate_pending_step(runtime, sess, identity, text):
    pending = runtime._pending_confirmation(sess)
    assert pending is not None
    if text.strip().casefold() == "покажи данные":
        await sess.append("user", text)
        payload = runtime._format_tool_result(pending.get("name") or "", pending.get("args") or {})
        prompt = runtime._human_confirmation(pending.get("name") or "", pending.get("args") or {})
        reply = f"Параметры действия:\n```json\n{payload}\n```\n\n{prompt}"
        await sess.append("assistant", reply)
        return reply
    raise AssertionError(f"Unexpected verdict: {text}")


async def _confirm_and_resume(runtime, sess, identity, text):
    pending = runtime._pending_confirmation(sess)
    assert pending is not None
    assert runtime.is_confirmation_verdict(text)
    spec = runtime.TOOL_REGISTRY.get(pending["name"])
    assert runtime.pending_rejection(pending, identity, sess, spec) is None
    assert await runtime._clear_pending(sess, expected=pending)
    await sess.append("user", text)
    with runtime.confirmed_dispatch_scope(identity, spec, pending["args"]):
        result = await runtime.call_tool(pending["name"], pending["args"])
    body = runtime._format_tool_result(pending["name"], result)
    seed = runtime._done_line(pending["name"], result, body)
    await sess.append("assistant", seed)
    return await runtime._run_tool_loop(sess, [], [], None, identity, seed_reply=seed)


@pytest.mark.asyncio
async def test_stale_work_task_edit_is_rejected_before_staging_and_reloads_in_same_turn(monkeypatch):
    """A stale expected_version from old chat history must NOT stage a doomed confirmation button.

    Instead, _dispatch_or_stage returns work_task_stale to the tool loop so the model
    reloads work_task_get and stages ONE valid confirmation button with the live version.
    """
    from app.agent import runtime
    from app.models import AgentMessage
    from app.services.planner import canonical_tasks

    transcript = []
    session_state: dict = {}
    executed_calls: list[tuple[str, dict]] = []

    class FakeSession:
        id = 78
        tenant_id = 7
        channel = "web"
        chat_id = "task:1:10"
        is_owner = True
        is_active = True
        state = session_state

        async def append(self, role, content, tool_calls=None, tool_call_id=None, tool_name=None):
            msg = NS(
                id=len(transcript) + 1,
                role=role,
                content=content,
                tool_name=tool_name or tool_call_id,
                tool_calls=tool_calls,
            )
            transcript.append(msg)
            return msg

        async def touch(self):
            return None

    sess = FakeSession()

    async def _set_pending(_sess, intent):
        session_state["pending_confirmation"] = intent

    async def _clear_pending(_sess, expected=None):
        if expected is not None and session_state.get("pending_confirmation") != expected:
            return False
        session_state.pop("pending_confirmation", None)
        return True

    async def _async_ret(val):
        return val

    identity = RuntimeIdentity(
        tenant_id=7,
        user_id=10,
        user_role_id=None,
        membership_id=1,
        membership_role_id=None,
        workspace_role_codename="OWNER",
        channel="web",
        chat_id="10",
        external_user_id="10",
        ai_chat_enabled=True,
        is_owner=True,
        member_grants=frozenset({"scheduling.task.view", "scheduling.task.update"}),
        user=NS(id=10, is_active=True),
    )

    async def _fake_task_get(task_id: int):
        assert task_id == 1
        return NS(id=1, version=33)

    async def _fake_call_tool(name: str, args: dict):
        executed_calls.append((name, dict(args)))
        if name == "work_task_get":
            return {"id": 1, "version": 33, "title": "Старая"}
        return {"id": 1, "version": 34, "title": args["changes"]["title"]}

    async def _fake_update_msg(row_id: int, *, content: str):
        for r in transcript:
            if r.id == row_id:
                r.content = content

    monkeypatch.setattr(AgentMessage.objects, "update_by_id", _fake_update_msg)
    monkeypatch.setattr(canonical_tasks.task_service, "get", _fake_task_get)
    monkeypatch.setattr(runtime, "_set_pending", _set_pending)
    monkeypatch.setattr(runtime, "_clear_pending", _clear_pending)
    monkeypatch.setattr(runtime, "call_tool", _fake_call_tool)
    monkeypatch.setattr(runtime, "refresh_runtime_identity", lambda _id: _async_ret(identity))
    monkeypatch.setattr(runtime, "_record_usage", lambda _s, _u: _async_ret(None))
    monkeypatch.setattr(runtime, "has_permission_by_codename", lambda _u, _k: True)
    monkeypatch.setattr(runtime, "_cost_today", lambda: _async_ret(0.0))
    monkeypatch.setattr(runtime, "_spend_remaining", lambda: _async_ret(None))

    seen_messages: list[list[dict]] = []
    llm_responses = iter(
        [
            # Iteration 1: model reuses stale version 23 from old chat history
            {
                "content": "",
                "usage": {},
                "tool_calls": [
                    {
                        "id": "stale-1",
                        "name": "work_task_edit",
                        "arguments": {
                            "task_id": 1,
                            "changes": {
                                "expected_version": 23,
                                "scope": "occurrence",
                                "title": "Активность дизайнеров Кирова",
                            },
                        },
                    }
                ],
            },
            # Iteration 2: model sees work_task_stale with current_version=33 and reloads task
            {
                "content": "",
                "usage": {},
                "tool_calls": [{"id": "reload-1", "name": "work_task_get", "arguments": {"task_id": 1}}],
            },
            # Iteration 3: model stages work_task_edit with fresh version 33
            {
                "content": "",
                "usage": {},
                "tool_calls": [
                    {
                        "id": "fresh-1",
                        "name": "work_task_edit",
                        "arguments": {
                            "task_id": 1,
                            "changes": {
                                "expected_version": 33,
                                "scope": "occurrence",
                                "title": "Активность дизайнеров Кирова",
                            },
                        },
                    }
                ],
            },
            # After user's single confirmation: model summarizes
            {
                "content": "Задача №1 обновлена.",
                "usage": {},
                "tool_calls": [],
            },
        ]
    )

    async def _fake_chat(messages, *_a, **_kw):
        seen_messages.append(list(messages))
        return next(llm_responses)

    monkeypatch.setattr(runtime, "_chat", _fake_chat)

    reply = await runtime._run_tool_loop(sess, [], [], None, identity)
    assert "Требуется подтверждение:" in reply
    assert "задача изменилась" not in reply
    assert session_state["pending_confirmation"]["args"]["changes"]["expected_version"] == 33
    assert any("work_task_stale" in str(m.get("content", "")) for m in seen_messages[1])

    done_reply = await _confirm_and_resume(runtime, sess, identity, "Да, подтверждаю: обновить задачу №1")
    assert "Готово" in done_reply and "Задача №1 обновлена." in done_reply
    assert executed_calls[-1] == (
        "work_task_edit",
        {
            "task_id": 1,
            "changes": {
                "expected_version": 33,
                "scope": "occurrence",
                "title": "Активность дизайнеров Кирова",
            },
        },
    )
