"""P22-T120: one confirmed paid save-and-launch, no duplicate payment or run gates (no DB)."""

import inspect

import pytest
from pydantic import ValidationError

from app.agent.prompts import TASK_SECTION
from app.agent.quick_replies import split_quick_replies
from app.agent.runtime import _done_line, _human_confirmation, _saved_task_marker
from app.agent.tools import TOOL_REGISTRY
from app.agent.toolset import work_tasks as tools
from app.api.v2 import tasks as api
from app.schemas.work_tasks import PlanPublication, PublishedPlan, RunReceipt
from app.web import chat as web_chat
from cli.commands import work_tasks as cli

__source_only__ = True


def test_task_prompt_uses_one_combined_publish_launch_and_no_prose_payment_gate():
    section = " ".join(TASK_SECTION.split())
    assert "запроси отдельное согласие на оплату" not in section
    assert "не задавай отдельный прозаический вопрос про оплату" in section
    assert "pay_with_own_account=true" in section
    assert 'work_task_publish(task_id, expected_version=task_version, plan=..., launch_request_key="...")' in section
    assert "ОДИН раз" in section
    assert "После подтверждения этой кнопки не вызывай `work_task_run`" in section
    assert "Не дублируй запуск после `work_task_publish` с launch_request_key" in section
    assert "`work_task_publish(task_id, expected_version=task_version, plan=...)` без launch_request_key" in section
    assert "work_task_schedule" in section


def test_web_task_prefix_names_one_button_for_payment_save_and_launch():
    source = inspect.getsource(web_chat.chat_send)
    assert "подключения, оплата и запуск требуют отдельных разрешений" not in source
    assert "Для платного анализа не задавай отдельный прозаический вопрос про оплату: проверь план с " in source
    assert "pay_with_own_account=true. Для немедленного выполнения, в том числе платного анализа, " in source
    assert "вызови work_task_publish с launch_request_key: одна стандартная кнопка подтверждает " in source
    assert "оплату, сохранение и запуск. Не дублируй запуск через work_task_run после " in source
    assert "подтверждённого work_task_publish с launch_request_key и не проси подтвердить " in source
    assert "сохранение плана ещё раз." in source


def test_publish_confirmation_gate_names_payment_save_and_launch_together():
    args = {"task_id": 17, "plan": {"pay_with_own_account": True}, "launch_request_key": "paid-17"}
    gate = _human_confirmation("work_task_publish", args)
    assert gate == (
        "Требуется подтверждение: сохранить план выполнения задачи №17 с оплатой со своего аккаунта "
        "и сразу запустить задачу №17."
    )
    body, options = split_quick_replies(gate)
    assert "Требуется подтверждение: " in body
    assert "сохранить план выполнения задачи №17" in body
    assert "с оплатой со своего аккаунта" in body
    assert "сразу запустить задачу №17" in body
    assert options[0].startswith("Да, подтверждаю:")
    assert options[1:] == ["Покажи данные", "Отмена"]

    publish_only = {"task_id": 17, "plan": {"pay_with_own_account": True}}
    assert "запустить" not in _human_confirmation("work_task_publish", publish_only)
    assert "оплатой" in _human_confirmation("work_task_publish", publish_only)
    free_launch = {"task_id": 17, "plan": {}, "launch_request_key": "free-17"}
    assert "оплатой" not in _human_confirmation("work_task_publish", free_launch)
    assert "сразу запустить задачу №17" in _human_confirmation("work_task_publish", free_launch)


def test_combined_launch_receipt_and_task_marker_are_human_readable():
    result = {"task_id": 17, "revision": 1, "task_version": 4, "run": {"run_id": 3, "status": "pending"}}
    assert _done_line("work_task_publish", result, "{}") == "Готово · план выполнения сохранён, запуск запрошен"
    assert _done_line("work_task_publish", {"task_id": 17, "revision": 1, "task_version": 4}, "{}") == (
        "Готово · план выполнения сохранён"
    )
    marker = _saved_task_marker("work_task_publish", {"task_id": 17, "launch_request_key": "paid-17"}, result)
    assert marker and marker["task_id"] == 17
    assert _saved_task_marker("work_task_run", {"task_id": 17}, {"run_id": 3}) is None


def test_publish_surfaces_expose_the_optional_launch_request_key():
    spec = TOOL_REGISTRY["work_task_publish"]
    assert spec.requires_confirmation is True
    properties = spec.parameters["properties"]
    assert "launch_request_key" in properties
    assert properties["launch_request_key"]["type"] == ["string", "null"]
    assert "launch_request_key" not in spec.parameters["required"]
    assert inspect.signature(tools.work_task_publish).parameters["launch_request_key"].default is None

    assert "launch_request_key" in PlanPublication.model_fields
    assert PlanPublication.model_fields["launch_request_key"].default is None
    assert PlanPublication.model_validate({"plan": {}, "expected_version": 1}).launch_request_key is None
    assert (
        PlanPublication.model_validate(
            {"plan": {}, "expected_version": 1, "launch_request_key": "paid-17"}
        ).launch_request_key
        == "paid-17"
    )
    with pytest.raises(ValidationError):
        PlanPublication.model_validate({"plan": {}, "expected_version": 1, "launch_request_key": ""})
    with pytest.raises(ValidationError):
        PlanPublication.model_validate({"plan": {}, "expected_version": 1, "launch_request_key": "x" * 129})
    receipt = RunReceipt(run_id=1, task_id=2, revision=1, status="pending")
    published = PublishedPlan(task_id=2, revision=1, task_version=3, run=receipt)
    assert published.run is not None and published.run.run_id == 1
    assert PublishedPlan(task_id=2, revision=1, task_version=3).run is None

    assert "launch_request_key" in inspect.signature(cli.publish_cmd).parameters
    command = next(route for route in api.router.routes if route.path == "/tasks/{task_id}/plan/publish")
    assert command.response_model_exclude_none is True
    request_model = next(
        parameter.field_info.annotation
        for parameter in command.dependant.body_params
        if getattr(parameter.field_info, "annotation", None) is not None
    )
    assert request_model is PlanPublication
