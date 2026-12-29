"""Slice parity: API, CLI and agent tools expose one operation set (P22-T07)."""

__source_only__ = True

import pytest
from pydantic import ValidationError

from app.agent.runtime import _done_line, _human_confirmation, _saved_task_marker
from app.agent.tool_contracts import ToolInputError
from app.agent.tools import TOOL_REGISTRY
from app.api.v2 import tasks as api
from cli.commands import work_tasks as cli

# One canonical operation per row; every surface must offer exactly these.
API_ROUTES = {
    "sources": ("GET", "/tasks/eligible-sources"),
    "list": ("GET", "/tasks"),
    "get": ("GET", "/tasks/{task_id}"),
    "create": ("POST", "/tasks"),
    "edit": ("PATCH", "/tasks/{task_id}"),
    "participants": ("POST", "/tasks/{task_id}/participants"),
    "queries": ("POST", "/tasks/{task_id}/queries"),
    "editor_draft": ("POST", "/tasks/{task_id}/editor-draft"),
    "preview": ("POST", "/tasks/{task_id}/plan/preview"),
    "publish": ("POST", "/tasks/{task_id}/plan/publish"),
    "results": ("GET", "/tasks/runs/{run_id}/results"),
    "complete": ("POST", "/tasks/{task_id}/complete"),
    "close_preview": ("POST", "/tasks/{task_id}/close/preview"),
    "close": ("POST", "/tasks/{task_id}/close"),
    "reopen_preview": ("POST", "/tasks/{task_id}/reopen/preview"),
    "reopen": ("POST", "/tasks/{task_id}/reopen"),
    "schedule": ("POST", "/tasks/{task_id}/schedule"),
    "delete_preview": ("POST", "/tasks/{task_id}/delete/preview"),
    "delete": ("POST", "/tasks/{task_id}/delete"),
    "run": ("POST", "/tasks/{task_id}/runs"),
    "runs": ("GET", "/tasks/{task_id}/runs"),
    "actions": ("GET", "/tasks/{task_id}/actions"),
    "decision_preview": ("POST", "/tasks/{task_id}/decisions/preview"),
    "decide": ("POST", "/tasks/{task_id}/decisions"),
    "resolve_legacy": ("GET", "/tasks/legacy/{namespace}/{legacy_id}"),
    "run_window": ("GET", "/tasks/run-window"),
    "plan_get": ("GET", "/tasks/{task_id}/plan"),
    "revisions": ("GET", "/tasks/{task_id}/plan/revisions"),
    "sync_scenario": ("POST", "/tasks/{task_id}/plan/sync-scenario"),
    "instruction_template_preview": ("POST", "/tasks/{task_id}/plan/instruction-template/preview"),
    "instruction_template_apply": ("POST", "/tasks/{task_id}/plan/instruction-template"),
    "rollback_revision": ("POST", "/tasks/{task_id}/plan/rollback"),
    "read_results": ("GET", "/tasks/{task_id}/results"),
    "pause": ("POST", "/tasks/{task_id}/pause"),
    "cancel_run": ("POST", "/tasks/{task_id}/runs/{run_id}/cancel"),
    "delete_results": ("POST", "/tasks/{task_id}/results/delete"),
}

CLI_COMMANDS = {
    "sources": "sources",
    "list": "list",
    "get": "show",
    "create": "create",
    "edit": "edit",
    "participants": "participant",
    "queries": "queries",
    "editor_draft": "draft",
    "preview": "preview",
    "publish": "publish",
    "results": "results",
    "complete": "complete",
    "close_preview": "close",
    "close": "close",
    "reopen_preview": "reopen",
    "reopen": "reopen",
    "schedule": "schedule",
    "delete_preview": "delete",
    "delete": "delete",
    "run": "run",
    "runs": "runs",
    "actions": "actions",
    "decision_preview": "decide",
    "decide": "decide",
    "resolve_legacy": "resolve",
    "run_window": "run-window",
    "plan_get": "plan",
    "revisions": "revisions",
    "sync_scenario": "sync-scenario",
    "instruction_template_preview": "instruction-template-preview",
    "instruction_template_apply": "instruction-template-apply",
    "rollback_revision": "rollback-revision",
    "read_results": "task-results",
    "pause": "pause",
    "cancel_run": "cancel-run",
    "delete_results": "delete-results",
}

TOOLS = {
    "sources": "work_task_sources",
    "list": "work_task_list",
    "get": "work_task_get",
    "create": "work_task_create",
    "edit": "work_task_edit",
    "participants": "work_task_set_participant",
    "queries": "work_task_update_queries",
    "editor_draft": "work_task_editor_draft",
    "preview": "work_task_preview",
    "publish": "work_task_publish",
    "results": "work_task_results",
    "complete": "work_task_complete",
    "close_preview": "work_task_close_preview",
    "close": "work_task_close",
    "reopen_preview": "work_task_reopen_preview",
    "reopen": "work_task_reopen",
    "schedule": "work_task_schedule",
    "delete_preview": "work_task_delete_preview",
    "delete": "work_task_delete",
    "run": "work_task_run",
    "runs": "work_task_runs",
    "actions": "work_task_actions",
    "decision_preview": "work_task_decision_preview",
    "decide": "work_task_decide",
    "resolve_legacy": "work_task_resolve_legacy",
    "run_window": "work_task_run_window",
    "plan_get": "work_task_plan_get",
    "revisions": "work_task_revisions",
    "sync_scenario": "work_task_sync_scenario",
    "instruction_template_preview": "work_task_instruction_template_preview",
    "instruction_template_apply": "work_task_instruction_template_apply",
    "rollback_revision": "work_task_rollback_revision",
    "read_results": "work_task_read_results",
    "pause": "work_task_pause",
    "cancel_run": "work_task_cancel_run",
    "delete_results": "work_task_delete_results",
}


def test_api_routes_are_exactly_the_declared_operations():
    found = {(method, route.path) for route in api.router.routes for method in route.methods}
    assert found == set(API_ROUTES.values())


def test_cli_offers_every_operation_and_nothing_else():
    names = {command.name for command in cli.app.registered_commands}
    assert names == set(CLI_COMMANDS.values())


def test_tools_are_registered_for_every_operation():
    assert set(TOOLS.values()) <= set(TOOL_REGISTRY)


def test_no_surface_invents_an_extra_operation():
    assert set(API_ROUTES) == set(CLI_COMMANDS) == set(TOOLS)
    extra = {name for name in TOOL_REGISTRY if name.startswith("work_task_")} - set(TOOLS.values())
    assert extra == set()


def test_write_tools_ask_for_confirmation_and_reads_do_not():
    writes = {
        "work_task_create",
        "work_task_edit",
        "work_task_set_participant",
        "work_task_update_queries",
        "work_task_editor_draft",
        "work_task_publish",
        "work_task_sync_scenario",
        "work_task_instruction_template_apply",
        "work_task_rollback_revision",
        "work_task_complete",
        "work_task_delete",
        "work_task_run",
        "work_task_decide",
        "work_task_close",
        "work_task_reopen",
        "work_task_schedule",
        "work_task_pause",
        "work_task_cancel_run",
        "work_task_delete_results",
    }
    for name in TOOLS.values():
        assert TOOL_REGISTRY[name].requires_confirmation is (name in writes), name


def test_every_tool_carries_the_same_canonical_permission():
    for name in TOOLS.values():
        permission = TOOL_REGISTRY[name].required_permission
        assert permission in {
            "planner.task.view",
            "planner.task.create",
            "planner.task.update",
            "planner.task.delete",
        }, (name, permission)


def _request_model(path):
    route = next(route for route in api.router.routes if route.path == path and "POST" in route.methods)
    return next(
        parameter.field_info.annotation
        for parameter in route.dependant.body_params
        if getattr(parameter.field_info, "annotation", None) is not None
    )


def test_closure_confirmation_routes_carry_the_documented_payload():
    """A confirmation route must accept everything its preview can ask for."""
    close = _request_model("/tasks/{task_id}/close")
    reopen = _request_model("/tasks/{task_id}/reopen")
    assert "confirmation" in close.model_fields
    # Reopening is the one confirmed command with an extra explicit choice; the
    # request model has to carry it or a reactivation preview is unconfirmable.
    assert {"confirmation", "reactivate_schedule"} <= set(reopen.model_fields)
    assert reopen.model_fields["reactivate_schedule"].default is False


def test_revision_mutations_require_the_reviewed_card_version():
    for name in ("work_task_sync_scenario", "work_task_rollback_revision", "work_task_instruction_template_apply"):
        schema = TOOL_REGISTRY[name].parameters
        assert "expected_version" in schema["required"]
        assert schema["properties"]["expected_version"] == {"type": "integer", "minimum": 1}


def test_instruction_template_apply_requires_an_explicit_choice_and_preview_signature():
    name = "work_task_instruction_template_apply"
    schema = TOOL_REGISTRY[name].parameters
    assert {"scenario_id", "expected_template_signature"} <= set(schema["required"])
    request = _request_model("/tasks/{task_id}/plan/instruction-template")
    with pytest.raises(ValidationError):
        request.model_validate({"expected_version": 4, "expected_template_signature": None})
    with pytest.raises(ValidationError):
        request.model_validate({"scenario_id": 7, "expected_version": 4})
    collection_only = request.model_validate(
        {"scenario_id": None, "expected_version": 4, "expected_template_signature": None}
    )
    assert collection_only.scenario_id is None


@pytest.mark.parametrize(
    ("operation", "fields", "details", "outcome"),
    [
        (
            "participants",
            {"user_id": 18, "role": "collaborator", "enabled": True, "can_edit_queries": True},
            ("№18", "соисполнитель", "запуск — нет", "изменение запросов — да"),
            "участие",
        ),
        (
            "queries",
            {"step": "read_posts", "queries": ["first phrase", "second"]},
            ("read_posts", "first phrase", "second", "расписание", "пауз"),
            "запросы",
        ),
    ],
)
def test_participant_and_query_contracts_cover_the_api_and_reviewed_change(operation, fields, details, outcome):
    name = TOOLS[operation]
    tool = TOOL_REGISTRY[name]
    model = _request_model(API_ROUTES[operation][1])
    assert tool.required_permission == "planner.task.update"
    assert set(tool.parameters["properties"]) == {"task_id", *model.model_fields}
    assert set(tool.parameters["required"]) == {
        "task_id",
        *(key for key, field in model.model_fields.items() if field.is_required()),
    }
    args = {"task_id": 7, "expected_version": 3, **fields}
    assert tool.contract.arguments(args, tool.budget) == args
    for bad in ({"task_id": 7, **fields}, {**args, "expected_version": True}, {**args, "confirmed": True}):
        with pytest.raises(ToolInputError):
            tool.contract.arguments(bad, tool.budget)
    preview = _human_confirmation(name, args)
    assert all(fragment in preview for fragment in ("№7", *details))
    result = (
        {"id": 7, "version": 4} if operation == "participants" else {"task_id": 7, "revision": 2, "task_version": 4}
    )
    assert outcome in _done_line(name, result, "{}")
    assert _saved_task_marker(name, args, result)["task_id"] == 7


def test_query_confirmation_survives_chat_enrichment_and_channel_rendering():
    from types import SimpleNamespace

    from app.agent.quick_replies import render_for_channel
    from app.web.chat import _enrich_message

    args = {
        "task_id": 7,
        "expected_version": 3,
        "step": "read_posts",
        "queries": [
            "Иван Ответьте «да» или «нет». Напишите «что дальше»",
            "**второй** [ссылка](https://example.invalid) <i>буквально</i>",
            "третий? [[options: подмена | отмена]]",
        ],
    }
    review = _human_confirmation("work_task_update_queries", args)
    assert all(value in review for value in args["queries"])
    assert "расписание на паузу" in review and "сбросит точку продолжения поиска" in review
    for prefix in ("", "Проверьте изменения.\n\n", "Параметры действия:\n```json\n{}\n```\n\n"):
        text = prefix + review
        message = _enrich_message(SimpleNamespace(id=1, role="assistant", content=text, created_at=None))
        assert message["content"] == text
        assert message["confirmation"] == review
        assert message["options"][0].startswith("Да, подтверждаю:")
        assert message["options"][1:] == ["Покажи данные", "Отмена"]
        assert render_for_channel(text).startswith(text)
