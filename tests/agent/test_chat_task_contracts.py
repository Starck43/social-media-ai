"""Verify the real task tool registry after retirement of its legacy writers."""

from app.agent.tools import get_tool, tool_specs


def test_task_tools_keep_registration_and_confirmation_metadata() -> None:
    assert get_tool("task_add") is None and get_tool("task_update") is None
    add = get_tool("work_task_create")
    update = get_tool("work_task_edit")
    assert add.confirm and add.required_permission == "planner.task.create"
    assert update.confirm and update.required_permission == "planner.task.update"
    specs = {spec["function"]["name"]: spec["function"] for spec in tool_specs()}
    assert "task_add" not in specs and "task_update" not in specs
    assert specs["work_task_create"]["parameters"]["properties"]["task"]["required"] == ["title"]
    assert "task_id" in specs["work_task_edit"]["parameters"]["required"]
