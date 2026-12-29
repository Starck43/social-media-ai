"""P22-T35: chat receipts name the owner's outcome, never tool/status internals."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from app.agent.runtime import _done_line, _saved_task_marker, _tool_failure_line
from app.services.task_chat import ChatScope
from app.web import chat as web_chat


def test_confirmed_edit_reads_as_one_human_sentence():
    line = _done_line(
        "work_task_edit",
        {"id": 1, "title": "Кто из дизайнеров Кирова был на мероприятиях", "status": "todo"},
        '{"status": "todo"}',
    )
    assert line == "Готово · задача обновлена: «Кто из дизайнеров Кирова был на мероприятиях»"
    assert "todo" not in line
    assert "work_task" not in line


def test_draft_success_is_not_reported_as_tool_failure():
    line = _done_line("work_task_editor_draft", {"task_id": 1, "version": 2, "saved": True}, '{"saved": true}')
    assert line == "Готово · черновик настроек сохранён"


def test_failed_draft_uses_a_bounded_russian_reason():
    line = _done_line(
        "work_task_editor_draft",
        {"error": "Invalid work task request", "code": "work_task_invalid_request"},
        "{}",
    )
    assert line == "Не удалось · сохранить черновик настроек: проверьте поля и повторите"
    assert "Invalid" not in line
    assert "work_task" not in line


def test_tool_error_keeps_the_same_bounded_russian_line():
    line = _tool_failure_line("work_task_editor_draft", ValueError("Invalid work task request"))
    assert line == "Не удалось · сохранить черновик настроек: проверьте поля и повторите"
    assert "Invalid" not in line and "work_task" not in line


def test_other_tools_use_human_russian_receipts_without_tool_names():
    line_source = _done_line("source_add", {"status": "created", "name": "Сообщество"}, "{}")
    assert line_source == "Готово · источник добавлен: «Сообщество»"
    assert "source_add" not in line_source

    line_scenario = _done_line(
        "scenario_create",
        {"status": "created", "scenario": {"id": 1755, "name": "Мероприятия и сотрудничество дизайнеров Кирова"}},
        "{}",
    )
    assert line_scenario == "Готово · сценарий создан: «Мероприятия и сотрудничество дизайнеров Кирова»"
    assert "scenario_create" not in line_scenario

    err_line = _tool_failure_line("scenario_create", RuntimeError("дубликат"))
    assert err_line == "Не удалось · создать сценарий: дубликат"
    assert "scenario_create" not in err_line


def test_only_a_successful_task_write_returns_a_marker():
    marker = _saved_task_marker("work_task_edit", {"task_id": 1}, {"id": 1})
    assert marker and marker["task_id"] == 1 and marker["at"]
    assert _saved_task_marker("work_task_get", {"task_id": 1}, {"id": 1}) is None
    assert _saved_task_marker("work_task_edit", {"task_id": 1}, {"error": "x"}) is None
    assert _saved_task_marker("work_task_edit", {}, {"id": 1})["task_id"] == 1
    assert _saved_task_marker("work_task_create", {}, {"id": 7})["task_id"] == 7
    assert _saved_task_marker("work_task_edit", {}, {}) is None
    assert _saved_task_marker("work_task_edit", {"task_id": 0}, {"id": 1}) is None
    assert _saved_task_marker("work_task_delete", {"task_id": 1}, {"id": 1}) is None
    assert _saved_task_marker("work_task_run", {"task_id": 1}, {"run_id": 3}) is None


@pytest.mark.asyncio
async def test_saved_task_receipt_is_read_once_for_the_task_conversation(monkeypatch):
    from app.models import AgentSession
    from app.models.managers import agent_session_manager

    state = {"task_saved": {"task_id": 1, "at": "2026-12-02T12:00:00+00:00"}}

    async def _fake_get(**_kwargs):
        return NS(id=55, state=dict(state))

    async def _fake_patch(_sid, updates):
        for key, value in updates.items():
            if value is None:
                state.pop(key, None)
            else:
                state[key] = value
        return dict(state)

    monkeypatch.setattr(AgentSession.objects, "get", _fake_get)
    monkeypatch.setattr(agent_session_manager.agent_sessions, "patch_state", _fake_patch)

    scope = ChatScope(kind="task", title="Дизайнеры Кирова", session_id=55, task_id=1)
    receipt = await web_chat._consume_saved_task(scope)
    assert receipt == {"task_id": 1, "title": "Дизайнеры Кирова", "href": "/web/tasks/1"}
    assert "task_saved" not in state

    assert await web_chat._consume_saved_task(scope) is None
    main = ChatScope(kind="main", title="Основной чат", session_id=55)
    assert await web_chat._consume_saved_task(main) is None


@pytest.mark.asyncio
async def test_confirmed_resume_omits_trailing_assistant_receipt_from_llm_prompt(monkeypatch):
    """Persisted receipt stays in transcript, but resumed LLM messages end on the user turn."""
    from app.agent import runtime
    from app.agent.confirmation import make_pending_intent
    from app.agent.identity import RuntimeIdentity
    from app.core.tenant_context import tenant_scope
    from app.models.managers import agent_session_manager

    identity = RuntimeIdentity(
        tenant_id=1,
        user_id=2,
        user_role_id=1,
        membership_id=10,
        membership_role_id=1,
        workspace_role_codename="owner",
        channel="web",
        chat_id="2",
        external_user_id="2",
        ai_chat_enabled=True,
        is_owner=True,
        member_grants=frozenset(),
        user=NS(id=2, is_active=True),
    )
    session_state: dict = {}
    appended: list[tuple[str, str]] = []

    class FakeSession:
        id = 1101
        tenant_id = 1
        channel = "web"
        chat_id = "task:1:2"
        is_active = True
        state = session_state

        async def append(self, role, content, **_kwargs):
            appended.append((role, content))
            return NS(id=len(appended))

        async def touch(self):
            return None

    sess = FakeSession()
    spec = runtime.TOOL_REGISTRY["scenario_create"]
    pending = make_pending_intent(
        identity,
        sess,
        spec,
        {"name": "Мероприятия и сотрудничество дизайнеров Кирова"},
        "call-1",
    )
    session_state["pending_confirmation"] = pending
    expected_seed = "Готово · сценарий создан: «Мероприятия и сотрудничество дизайнеров Кирова»"

    async def _async_ret(val):
        return val

    monkeypatch.setattr(agent_session_manager.agent_sessions, "get_or_create", lambda **_kw: _async_ret(sess))
    monkeypatch.setattr(runtime, "tenant_daily_cost_limit", lambda _tid: _async_ret(None))
    monkeypatch.setattr(runtime, "refresh_runtime_identity", lambda _id: _async_ret(identity))
    monkeypatch.setattr(runtime, "has_permission_by_codename", lambda _u, _k: True)
    monkeypatch.setattr(runtime, "_clear_pending", lambda _s, expected=None: _async_ret(True))
    monkeypatch.setattr(
        runtime,
        "call_tool",
        lambda _n, _a: _async_ret(
            {"status": "created", "scenario": {"id": 1755, "name": "Мероприятия и сотрудничество дизайнеров Кирова"}}
        ),
    )
    monkeypatch.setattr(runtime, "_write_tool_result", lambda _s, _p, _b: _async_ret(4140))
    monkeypatch.setattr(runtime, "tool_specs_for", lambda _id: [])

    async def _fake_build_messages(_s, _id, *, through_id=None, resume_from=None, **_kw):
        assert through_id == 2
        assert resume_from == 4140
        return [
            {"role": "system", "content": "sys"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "call-1", "type": "function"}]},
            {"role": "tool", "tool_call_id": "call-1", "content": '{"status":"created"}'},
            {"role": "user", "content": "Да, подтверждаю: создать сценарий"},
            {"role": "assistant", "content": expected_seed},
        ]

    captured: dict = {}

    async def _fake_loop(_s, messages, _specs, _limit, _id, *, seed_reply=None):
        captured["messages"] = list(messages)
        captured["seed_reply"] = seed_reply
        return f"{seed_reply}\n\nСценарий готов, подключить к задаче?"

    monkeypatch.setattr(runtime, "_build_messages", _fake_build_messages)
    monkeypatch.setattr(runtime, "_run_tool_loop", _fake_loop)

    inbound = NS(channel="web", chat_id="2", user_id="2", text="Да, подтверждаю: создать сценарий")
    resolution = NS(tenant_id=1, onboarded=False)
    with tenant_scope(1):
        out = await runtime._handle_authorized_turn(inbound, resolution, identity)

    assert appended == [
        ("user", "Да, подтверждаю: создать сценарий"),
        ("assistant", expected_seed),
    ]
    assert captured["seed_reply"] == expected_seed
    assert captured["messages"][-1] == {"role": "user", "content": "Да, подтверждаю: создать сценарий"}
    assert "scenario_create" not in out
