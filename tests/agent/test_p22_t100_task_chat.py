"""Commands offered and accepted in an existing web task conversation."""

from types import SimpleNamespace

import pytest

from app.agent import confirmation, runtime
from app.agent.confirmation import make_pending_intent, pending_rejection
from app.agent.identity import RuntimeIdentity
from app.agent.tools import TOOL_REGISTRY, tool_specs

__source_only__ = True

ACTOR = RuntimeIdentity(
    tenant_id=7,
    user_id=10,
    membership_id=3,
    channel="web",
    chat_id="10",
    external_user_id="10",
    membership_role_id=None,
    user_role_id=None,
    is_owner=True,
    ai_chat_enabled=True,
    user=SimpleNamespace(id=10),
)


def _chat(chat_id="task:17:10"):
    return SimpleNamespace(id=55, tenant_id=7, channel="web", chat_id=chat_id, is_active=True)


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("task_add", {"name": "copy", "cron": "0 6 * * *", "job_type": "digest"}),
        ("task_pause", {"name": "copy"}),
        ("task_update", {"name": "copy"}),
        ("task_remove", {"name": "copy"}),
        ("work_task_create", {"task": {"title": "copy"}}),
        ("work_task_publish", {"task_id": 18, "expected_version": 3, "plan": {}, "launch_request_key": "manual-1"}),
        ("work_task_edit", {"task_id": 18, "changes": {"title": "other"}}),
        ("work_task_run", {"task_id": 18, "request_key": "other", "expected_revision": 2}),
        ("work_task_run", {"task_id": 17, "request_key": "unpinned"}),
        ("work_task_run", {"task_id": 17, "request_key": "boolean", "expected_revision": True}),
        ("work_task_run", {"task_id": 17, "request_key": "zero", "expected_revision": 0}),
    ],
)
def test_card_rejects_staging_and_previous_intents_but_main_keeps_card_commands(name, args, monkeypatch):
    spec = TOOL_REGISTRY[name]
    main = _chat("10")
    with monkeypatch.context() as old:
        old.setattr(confirmation, "task_command_refusal", lambda *_: None)
        pending = make_pending_intent(ACTOR, main, spec, args, "call")
    assert pending
    if name.startswith("task_"):
        assert make_pending_intent(ACTOR, main, spec, args, "call") is None
        assert pending_rejection(pending, ACTOR, main, spec) == "task_context_changed"
    else:
        assert pending_rejection(pending, ACTOR, main, spec) is None
        assert make_pending_intent(ACTOR, main, spec, args, "call")
    # Same session id, authority, contract and digest as a pending pre-upgrade action.
    assert pending_rejection(pending, ACTOR, _chat(), spec) == "task_context_changed"
    assert make_pending_intent(ACTOR, _chat(), spec, args, "call") is None


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("work_task_publish", {"expected_version": 3, "plan": {}}),
        (
            "work_task_publish",
            {"expected_version": 3, "plan": {"pay_with_own_account": True}, "launch_request_key": "k"},
        ),
        ("work_task_run", {"expected_revision": 2, "request_key": "reviewed"}),
        ("work_task_schedule", {"expected_version": 3, "revision": 2, "enabled": True}),
    ],
)
def test_current_card_retains_its_one_actor_bound_confirmation(name, args):
    spec = TOOL_REGISTRY[name]
    pending = make_pending_intent(ACTOR, _chat(), spec, {"task_id": 17, **args}, "call")
    assert pending and pending_rejection(pending, ACTOR, _chat(), spec) is None
    assert pending_rejection(pending, ACTOR, _chat("task:18:10"), spec) == "task_context_changed"
    assert pending_rejection(pending, ACTOR, _chat("task:17:11"), spec) == "session_mismatch"


@pytest.mark.asyncio
async def test_card_filters_the_model_and_refuses_the_unguarded_one_off_even_if_requested():
    specs = tool_specs()
    main = {s["function"]["name"]: s["function"] for s in specs}
    assert not TOOL_REGISTRY["task_execute_once"].confirm
    hidden = {"task_execute_once", "task_add", "task_update", "task_pause", "task_remove", "work_task_create"}
    assert hidden <= main.keys()
    legacy = hidden - {"work_task_create"}
    visible = {s["function"]["name"] for s in runtime._conversation_tools(_chat("10"), specs)}
    assert visible == main.keys() - legacy
    telegram = SimpleNamespace(channel="telegram", chat_id="10")
    assert runtime._conversation_tools(telegram, specs) == specs
    assert confirmation.task_command_refusal(telegram, TOOL_REGISTRY["task_add"], {}) is None
    assert {"work_task_create", "work_task_resolve_legacy", "work_task_delete_preview", "task_get"} <= visible
    for name in legacy:
        reply, stop = await runtime._dispatch_or_stage(_chat("10"), name, {}, "call", ACTOR)
        assert stop and "карточк" in reply
    card = {s["function"]["name"]: s["function"] for s in runtime._conversation_tools(_chat(), specs)}
    assert not hidden.intersection(card)
    assert {"work_task_publish", "work_task_run", "work_task_schedule", "task_vk_connections"} <= card.keys()
    assert "expected_revision" in card["work_task_run"]["parameters"]["required"]
    assert "expected_revision" not in main["work_task_run"]["parameters"]["required"]
    for name in hidden:
        reply, stop = await runtime._dispatch_or_stage(_chat(), name, {}, "call", ACTOR)
        assert stop and "карточк" in reply


def test_explicit_launch_does_not_require_a_payment_phrase_or_republication():
    import inspect

    from app.agent.prompts import TASK_SECTION
    from app.web.chat import chat_send

    task = " ".join(TASK_SECTION.split())
    assert "Если владелец уже согласовал платный анализ" not in task
    assert "не требуй слов «с оплатой»" in task
    assert "не предупреждай отдельно о стоимости модели" in task
    assert "не запускай повторно по вопросу о статусе" in task
    assert "При отказе остановись" in task
    web = inspect.getsource(chat_send)
    assert "Если план уже опубликован и не меняется" in web
    assert "work_task_run с expected_revision" in web
    assert "не публикуй план повторно" in web
    assert "не требуй слов «с оплатой»" in web
