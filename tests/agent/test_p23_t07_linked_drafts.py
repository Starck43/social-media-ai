"""The registered chat-only operation is separate from advice and generic task CRUD."""

from types import SimpleNamespace

import pytest

from app.agent import runtime
from app.agent.confirmation import task_command_refusal
from app.agent.prompts import TASK_SECTION
from app.agent.tool_contracts import ToolInputError
from app.agent.tools import TOOL_REGISTRY

__source_only__ = True
NAME = "task_plan_drafts"


@pytest.mark.parametrize("card", [False, True])
def test_linked_draft_route_and_advisory_boundary(card):
    session = SimpleNamespace(
        channel="web", chat_id="task:42:7" if card else "7", state={"advisory_exchange_active": True}
    )
    functions = {
        s["function"]["name"]: s["function"] for s in runtime._conversation_tools(session, runtime.tool_specs_for(None))
    }
    assert NAME in functions and NAME in TASK_SECTION
    assert ("work_task_create" in functions) is (not card)
    assert TOOL_REGISTRY[NAME].confirm and TOOL_REGISTRY[NAME].required_permission == "planner.task.create"
    assert set(functions[NAME]["parameters"]["properties"]) == {"steps"}
    for name in ("task_plan_advice", NAME):
        step = functions[name]["parameters"]["properties"]["steps"]["items"]
        assert {"reuse_task_id", "result_kind", "depends_on"} <= step["properties"].keys()
    assert not runtime._is_advisory_turn(session, [], user_request="Создай связанные черновики без запуска.")
    assert runtime._is_advisory_turn(session, [], user_request="Предложи цепочку, ничего не создавай.")
    assert NAME not in {s["function"]["name"] for s in runtime._advisory_only_tools(runtime.tool_specs_for(None))}


def test_card_scope_covers_nested_reuse_and_generic_creation():
    session = SimpleNamespace(channel="web", chat_id="task:42:7")
    assert task_command_refusal(session, TOOL_REGISTRY["work_task_create"], {"task": {"title": "New"}})
    for name in ("task_plan_advice", NAME):
        for target in (True, "42", 43):
            assert task_command_refusal(session, TOOL_REGISTRY[name], {"steps": [{"reuse_task_id": target}]})
    assert task_command_refusal(session, TOOL_REGISTRY[NAME], {"steps": [{"key": "new"}]})


@pytest.mark.parametrize(
    "extra",
    [
        {"reuse_task_id": True},
        {"expected_version": 1},
        {"predecessor_id": 42},
        {"pin": {"run_id": 12, "artifact_id": 7}},
        {"launch_request_key": "now"},
        {"visibility": "workspace"},
        {"recurrence": "FREQ=DAILY"},
        {"result_kind": "run"},
    ],
)
def test_no_implicit_authority_in_plan_steps(extra):
    spec = TOOL_REGISTRY[NAME]
    with pytest.raises(ToolInputError):
        spec.contract.arguments({"steps": [{"key": "a", "title": "A", "output": "B", **extra}]}, spec.budget)
