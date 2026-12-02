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


def test_other_tools_keep_their_status_receipt():
    assert _done_line("source_add", {"status": "created", "name": "Сообщество"}, "{}") == (
        "Готово · source_add: создано «Сообщество»"
    )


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
