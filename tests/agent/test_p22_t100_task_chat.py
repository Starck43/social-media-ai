"""Commands offered and accepted in an existing web task conversation."""

import re
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.agent import runtime
from app.agent.confirmation import make_pending_intent, pending_rejection, task_command_refusal
from app.agent.identity import RuntimeIdentity
from app.agent.tools import TOOL_REGISTRY, call_tool, tool_specs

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
        ("work_task_create", {"task": {"title": "copy"}}),
        ("work_task_publish", {"task_id": 18, "expected_version": 3, "plan": {}, "launch_request_key": "manual-1"}),
        ("work_task_edit", {"task_id": 18, "changes": {"title": "other"}}),
        (
            "work_task_instruction_template_apply",
            {
                "task_id": 18,
                "scenario_id": 2,
                "expected_version": 3,
                "expected_template_signature": "reviewed",
            },
        ),
        ("work_task_run", {"task_id": 18, "request_key": "other", "expected_revision": 2}),
        ("work_task_run", {"task_id": 17, "request_key": "unpinned"}),
        ("work_task_run", {"task_id": 17, "request_key": "boolean", "expected_revision": True}),
        ("work_task_run", {"task_id": 17, "request_key": "zero", "expected_revision": 0}),
    ],
)
def test_card_rejects_staging_and_previous_intents_but_main_keeps_card_commands(name, args):
    spec = TOOL_REGISTRY[name]
    main = _chat("10")
    pending = make_pending_intent(ACTOR, main, spec, args, "call")
    assert pending and pending_rejection(pending, ACTOR, main, spec) is None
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
        (
            "work_task_instruction_template_apply",
            {"scenario_id": None, "expected_version": 3, "expected_template_signature": None},
        ),
    ],
)
def test_current_card_retains_its_one_actor_bound_confirmation(name, args):
    spec = TOOL_REGISTRY[name]
    pending = make_pending_intent(ACTOR, _chat(), spec, {"task_id": 17, **args}, "call")
    assert pending and pending_rejection(pending, ACTOR, _chat(), spec) is None
    assert pending_rejection(pending, ACTOR, _chat("task:18:10"), spec) == "task_context_changed"
    assert pending_rejection(pending, ACTOR, _chat("task:17:11"), spec) == "session_mismatch"


RETIRED = {"task_add", "task_pause", "task_remove", "task_update", "task_execute_once"}


@pytest.mark.parametrize("channel", ["web", "telegram", "max"])
@pytest.mark.asyncio
async def test_channel_exposes_only_card_writes_and_refuses_old_approvals(channel):
    actor = replace(ACTOR, channel=channel)
    session = _chat("10")
    session.channel = channel
    tools = {schema["function"]["name"] for schema in runtime.tool_specs_for(None)}
    assert not RETIRED.intersection(tools)
    assert {"work_task_create", "work_task_resolve_legacy", "work_task_delete_preview", "task_get"} <= tools
    create = TOOL_REGISTRY["work_task_create"]
    args = {"task": {"title": "One card"}}
    pending = make_pending_intent(actor, session, create, args, "call")
    assert pending and pending_rejection(pending, actor, session, create) is None
    assert pending_rejection(pending, replace(actor, ai_chat_enabled=False), session, create) is not None
    for name in RETIRED:
        assert name not in TOOL_REGISTRY
        stale = {**pending, "name": name}
        assert pending_rejection(stale, actor, session, TOOL_REGISTRY.get(name)) == "tool_changed"
        with pytest.raises(LookupError, match="Unknown tool"):
            await call_tool(name, {})
        reply, stop = await runtime._dispatch_or_stage(session, name, {}, "call", actor)
        assert stop and "карточк" in reply


@pytest.mark.asyncio
async def test_card_filters_creation_and_requires_reviewed_revision():
    specs = tool_specs()
    main = {s["function"]["name"]: s["function"] for s in specs}
    assert runtime._conversation_tools(_chat("10"), specs) == specs
    card = {s["function"]["name"]: s["function"] for s in runtime._conversation_tools(_chat(), specs)}
    assert not (RETIRED | {"work_task_create"}).intersection(card)
    assert {"work_task_publish", "work_task_run", "work_task_schedule", "task_vk_connections"} <= card.keys()
    assert "expected_revision" in card["work_task_run"]["parameters"]["required"]
    assert "expected_revision" not in main["work_task_run"]["parameters"]["required"]
    assert {"work_task_instruction_template_preview", "work_task_instruction_template_apply"} <= card.keys()
    for name in RETIRED | {"work_task_create"}:
        reply, stop = await runtime._dispatch_or_stage(_chat(), name, {}, "call", ACTOR)
        assert stop and "карточк" in reply


def test_instruction_draft_preview_belongs_to_the_open_card():
    tool = TOOL_REGISTRY["work_task_instruction_template_preview"]
    assert not tool.confirm
    assert task_command_refusal(_chat(), tool, {"task_id": 17, "scenario_id": 2}) is None
    assert task_command_refusal(_chat(), tool, {"task_id": 18, "scenario_id": 2})


def test_confirmation_names_the_instruction_template_action():
    name = "work_task_instruction_template_apply"
    switch = runtime._human_confirmation(name, {"task_id": 17, "scenario_id": 2})
    assert "сценария №2" in switch and "ревизии задачи №17" in switch
    assert "с оплатой анализа при запуске" in switch
    disable = runtime._human_confirmation(name, {"task_id": 17, "scenario_id": None})
    assert "отключить анализ" in disable and "задаче №17" in disable


@pytest.mark.asyncio
@pytest.mark.parametrize("base", ["", "Custom base prompt"])
async def test_current_tasks_and_historical_links_use_distinct_tools(monkeypatch, base):
    from app.agent import identity
    from app.core.tenant_context import tenant_scope

    monkeypatch.setattr(runtime, "settings", SimpleNamespace(AGENT_SYSTEM_PROMPT=base))
    monkeypatch.setattr(identity, "current_memory_actor", lambda: None)
    with tenant_scope(None):
        prompt = await runtime.build_system_prompt()
    if base:
        assert prompt.startswith(base)
    assert "AgentTask" not in prompt and "task_* tools" not in prompt
    assert 'work_task_list(view="mine")' in prompt
    assert 'work_task_resolve_legacy(namespace="agent", legacy_id=...)' in prompt
    assert "Если связи нет, остановись" in prompt
    assert not RETIRED.intersection(re.findall(r"\btask_\w+", prompt))

    tools = {spec["function"]["name"]: spec["function"] for spec in runtime.tool_specs_for(None)}
    assert "mine" in tools["work_task_list"]["parameters"]["properties"]["view"]["enum"]
    for name, current in (
        ("task_list", "work_task_list"),
        ("task_get", "work_task_get"),
        ("task_result", "work_task_read_results"),
    ):
        assert current in tools
        description = tools[name]["description"]
        assert "стар" in description.lower() and current in description
        assert TOOL_REGISTRY[name].required_permission == "scheduling.task.view"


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


def test_retired_commands_have_no_python_writer_in_the_application():
    from app.agent.toolset import tasks
    from app.services import task_launch

    assert not RETIRED.intersection(vars(tasks))
    assert not {"launch_social_task", "execute_task_launch", "launch_identity"}.intersection(vars(task_launch))
    assert {"task_list", "task_get", "task_result", "task_plan"} <= vars(tasks).keys()
    assert callable(task_launch.launch_published_task)
