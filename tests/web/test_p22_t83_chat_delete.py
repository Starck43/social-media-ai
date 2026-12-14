"""P22-T83: a confirmation grants deletion of one message in one selected private conversation."""

from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from app.core.config import settings
from app.models.managers.agent_message_manager import agent_messages
from app.models.managers.agent_session_manager import agent_sessions
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_chat import task_chat_service
from app.web.chat import chat_message_delete
from tests.planner.test_p22_t01_task_identity_db import actor, task_world  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_delete_is_bound_to_the_selected_conversation(task_world, monkeypatch):  # noqa: F811
    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    user = task_world.users[0]
    csrf = SimpleNamespace(verify_token=lambda token: token == "synthetic")
    request = SimpleNamespace(
        headers={"accept": "application/json"},
        app=SimpleNamespace(state=SimpleNamespace(csrf_manager=csrf)),
        state=SimpleNamespace(
            web_user=user, tenant_id=task_world.tenants[0].id, web_perms=SimpleNamespace(can_open_chat=True)
        ),
    )
    with actor(task_world, 0):
        first = await task_service.create(CreateTask(title="First"))
        second = await task_service.create(CreateTask(title="Second"))
        main = await agent_sessions.get_or_create(channel="web", chat_id=str(user.id))
        sid = (await task_chat_service.ensure_task_conversation(first.id)).session_id
        selector = f"task:{first.id}"
        other = f"task:{second.id}"
        global_turn = await agent_messages.append(session_id=main.id, role="user", content="Main")
        selected = await agent_messages.append(session_id=sid, role="assistant", content="Delete only this")
        kept = await agent_messages.append(session_id=sid, role="user", content="Keep")

        async def delete(turn, conversation, token="synthetic"):
            return await chat_message_delete(request, turn.id, token, conversation)

        assert (await delete(selected, selector, "invalid")).status_code == 403
        assert (await delete(global_turn, "task:bad")).status_code == 403
        assert (await delete(global_turn, selector)).status_code == 404
        assert (await delete(selected, "main")).status_code == 404
        assert (await delete(selected, other)).status_code == 404
        assert (await task_chat_service.conversation(second.id)).session_id is None
        assert (await delete(selected, selector)).status_code == 200
        assert (await delete(selected, selector)).status_code == 404
        assert [row.id for row in await agent_messages.recent(sid)] == [kept.id]
        assert [row.id for row in await agent_messages.recent(main.id)] == [global_turn.id]
        assert (await delete(global_turn, "main")).status_code == 200
        assert not await agent_messages.recent(main.id)
