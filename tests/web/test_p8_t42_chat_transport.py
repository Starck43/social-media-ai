"""Selected chat context stays explicit and is revalidated before dispatch."""

from __future__ import annotations

from types import ModuleType, SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.source_import_isolation import load_isolated_source

__source_only__ = True


def _module(name, **values):
    module = ModuleType(name)
    module.__dict__.update(values)
    return module


def _request():
    return SimpleNamespace(
        headers={"x-requested-with": "XMLHttpRequest", "accept": "application/json"},
        state=SimpleNamespace(
            web_user=SimpleNamespace(id=7),
            tenant_id=12,
            memberships=[],
            web_perms=SimpleNamespace(can_open_chat=True),
        ),
    )


def _load_chat(*, confirmation_pending=False):
    turns = []

    async def handle_web_message(text, *, tenant_id, user_id, role_id=None, role_codename=None, **kwargs):
        turns.append((text, tenant_id, user_id, role_id, role_codename))
        return "ok"

    async def confirmation(_user_id):
        return confirmation_pending

    async def transcript(_user_id):
        return []

    deps = _module(
        "app.web.deps",
        add_flash=lambda *args: None,
        ensure_csrf=lambda *_args: True,
        render=lambda *args, **kwargs: None,
        render_section_denied=lambda *args, **kwargs: None,
    )
    nav = _module("app.web.nav", section_of=lambda _path: None)

    async def web_session_id(_user_id):
        return None

    runtime = _module(
        "app.agent.runtime",
        LIMIT_REACHED_PREFIX="LIMIT:",
        handle_web_message=handle_web_message,
        web_session_id=web_session_id,
    )
    module = load_isolated_source(
        "app.web._p8_t42_chat_under_test",
        "app/web/chat.py",
        imports={
            "app.web.deps": deps,
            "app.web.nav": nav,
            "app.agent.runtime": runtime,
        },
    )
    module._confirmation_pending = confirmation
    module._transcript = transcript
    module._display_transcript = lambda _items: []
    return module, turns


@pytest.mark.parametrize("conversation", ["main", "task:9"])
def test_retired_selection_is_rejected_before_binding_or_confirmation(conversation):
    module, turns = _load_chat(confirmation_pending=True)
    app = FastAPI()
    app.include_router(module.router, prefix="/web")

    @app.middleware("http")
    async def add_actor(request, call_next):
        request.scope["state"] = vars(_request().state)
        return await call_next(request)

    async def forbidden(*args, **kwargs):
        pytest.fail("A numeric selector must not allocate or open a conversation")

    module._scope_for = forbidden
    response = TestClient(app).post(
        "/web/chat",
        headers={"accept": "application/json"},
        data={"text": "да", "_csrf": "csrf", "task_id": 31, "conversation": conversation},
    )
    assert response.status_code == 410
    assert response.json()["code"] == "task_selection_retired"
    assert turns == []


@pytest.mark.parametrize(
    "selector", ["31", "agent_task:31", "task:0", "task:01", "task:²", "task:2147483648", "task:" + "9" * 5000]
)
async def test_invalid_conversation_never_reaches_main_chat(selector):
    module, turns = _load_chat()
    response = await module.chat_send(_request(), text="да", token="csrf", conversation=selector)
    assert response.status_code == 403
    assert turns == []


async def test_task_confirmation_reply_keeps_existing_confirmation_protocol():
    module, turns = _load_chat(confirmation_pending=True)
    await _bind_task_scope(module)
    response = await module.chat_send(_request(), text="да", token="csrf", conversation="task:9")
    assert response.status_code == 200
    assert turns == [("да", 12, 7, None, None)]


def _task_scope():
    return SimpleNamespace(
        kind="task",
        is_task=True,
        task_id=9,
        title="Задача",
        scenario_name="",
        step="",
        session_id=None,
        delegation=True,
        reason="",
    )


async def _bind_task_scope(module):
    async def scope_for(_value, *, allocate):
        assert allocate is True
        return _task_scope()

    async def tabs(_request):
        return {"conversation_tabs": [], "saved_cursor": None}

    module._scope_for = scope_for
    module._tabs = tabs


async def test_clear_command_reaches_the_runtime_unwrapped_in_a_task_conversation():
    """The clear button posts `/stop`; the task topic must not turn it into a prompt."""
    module, turns = _load_chat()
    await _bind_task_scope(module)

    response = await module.chat_send(_request(), text="/stop", token="csrf", conversation="task:9")

    assert response.status_code == 200
    assert turns == [("/stop", 12, 7, None, None)]


async def test_task_question_keeps_its_server_resolved_topic():
    module, turns = _load_chat()
    await _bind_task_scope(module)

    response = await module.chat_send(_request(), text="Покажи результат", token="csrf", conversation="task:9")

    assert response.status_code == 200
    assert turns[0][0].startswith("[Разговор по задаче: #9 Задача")
    assert turns[0][0].endswith("\nПокажи результат")
