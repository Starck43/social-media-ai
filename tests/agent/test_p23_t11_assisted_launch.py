"""Unit and contract tests for P23-T11 assisted resource handoff and T09 launch confirmation."""

from types import MappingProxyType, SimpleNamespace

import pytest

from app.agent import runtime
from app.agent.confirmation import task_command_refusal
from app.agent.prompts import TASK_SECTION
from app.agent.quick_replies import split_quick_replies
from app.agent.tool_contracts import ToolInputError
from app.agent.tools import TOOL_REGISTRY
from app.agent.toolset import assisted_launch
from app.agent.toolset.assisted_launch import (
    LAUNCH_OPERATIONS,
    launch_confirm_verdict,
    launch_review,
    public_launch_args,
    task_resource_handoff,
)
from app.integrations.catalog.task_capabilities import (
    CAPABILITIES,
    OPERATION_SPECS,
    Capability,
    Direction,
    OperationInputPort,
    OperationSpec,
    PinKind,
    ResourceKind,
    TaskKind,
    TaskPort,
)

__source_only__ = True


@pytest.mark.parametrize("card", [False, True])
def test_tools_registered_in_both_chats_and_review_hidden_from_model(card):
    session = SimpleNamespace(
        channel="web", chat_id="task:42:7" if card else "7", state={"advisory_exchange_active": True}
    )
    functions = {
        schema["function"]["name"]: schema["function"]
        for schema in runtime._conversation_tools(session, runtime.tool_specs_for(None))
    }
    for name in ("task_resource_handoff", "task_launch_preview", "task_launch_confirm"):
        assert name in functions and name in TASK_SECTION
    assert not TOOL_REGISTRY["task_resource_handoff"].confirm
    assert not TOOL_REGISTRY["task_launch_preview"].confirm
    assert TOOL_REGISTRY["task_launch_confirm"].confirm
    assert TOOL_REGISTRY["task_launch_confirm"].required_permission == "planner.task.update"
    assert set(functions["task_launch_confirm"]["parameters"]["properties"]) == {
        "task_id",
        "operation",
        "expected_version",
        "expected_revision",
    }
    assert "review" not in functions["task_launch_confirm"]["parameters"]["properties"]

    advisory_names = {s["function"]["name"] for s in runtime._advisory_only_tools(runtime.tool_specs_for(None))}
    assert "task_resource_handoff" in advisory_names
    assert "task_launch_preview" in advisory_names
    assert "task_launch_confirm" not in advisory_names


def test_wrong_anchors_non_web_channel_and_invalid_operations_refused():
    card_session = SimpleNamespace(channel="web", chat_id="task:42:7")
    tg_session = SimpleNamespace(channel="telegram", chat_id="7")

    assert task_command_refusal(
        tg_session,
        TOOL_REGISTRY["task_launch_confirm"],
        {"task_id": 42, "operation": "activate", "expected_version": 1, "expected_revision": 1},
    )

    for bad_target in (True, "42", 43, 0, -1):
        assert task_command_refusal(
            card_session,
            TOOL_REGISTRY["task_resource_handoff"],
            {"task_id": bad_target, "operation": "disk.list_folder"},
        )
        assert task_command_refusal(
            card_session,
            TOOL_REGISTRY["task_launch_preview"],
            {"task_id": bad_target, "operation": "activate"},
        )
        assert task_command_refusal(
            card_session,
            TOOL_REGISTRY["task_launch_confirm"],
            {"task_id": bad_target, "operation": "activate", "expected_version": 1, "expected_revision": 1},
        )

    assert (
        task_command_refusal(
            card_session,
            TOOL_REGISTRY["task_resource_handoff"],
            {"task_id": 42, "operation": "disk.list_folder"},
        )
        is None
    )
    assert (
        task_command_refusal(
            card_session,
            TOOL_REGISTRY["task_launch_confirm"],
            {"task_id": 42, "operation": "activate", "expected_version": 2, "expected_revision": 1},
        )
        is None
    )
    for bad_args in (
        {"task_id": 42, "operation": "erp.sync", "expected_version": 1, "expected_revision": 1},
        {"task_id": 42, "operation": "activate", "expected_version": 0, "expected_revision": 1},
        {"task_id": 42, "operation": "activate", "expected_version": 1, "expected_revision": True},
    ):
        assert task_command_refusal(card_session, TOOL_REGISTRY["task_launch_confirm"], bad_args)


@pytest.mark.parametrize(
    "extra",
    [
        {"grant_access": True},
        {"confirmation": "forged-token"},
        {"launch_request_key": "now"},
        {"operation": "execute_now"},
        {"expected_version": True},
        {"expected_revision": "1"},
    ],
)
def test_launch_confirm_contract_rejects_extra_or_untyped_fields(extra):
    spec = TOOL_REGISTRY["task_launch_confirm"]
    payload = {"task_id": 42, "operation": "activate", "expected_version": 2, "expected_revision": 1, **extra}
    with pytest.raises(ToolInputError):
        spec.contract.arguments(payload, spec.budget)


def test_grant_approval_phrases_block_launch_and_activation_commands_exit_advisory():
    session = SimpleNamespace(channel="web", chat_id="7", state={"advisory_exchange_active": True})
    assert not runtime._is_advisory_turn(session, [], user_request="Включи запуск задачи №42.")
    assert not runtime._is_advisory_turn(session, [], user_request="Приостанови запуск задачи №42.")
    assert not runtime._is_advisory_turn(session, [], user_request="Возобнови запуск задачи №42.")
    assert not runtime._is_advisory_turn(session, [], user_request="Отмени запуск задачи №42.")
    assert runtime._is_advisory_turn(session, [], user_request="Проверь готовность запуска задачи №42.")
    assert runtime._GRANT_OR_CONNECT_RE.search("Доступ к папке одобрен")
    assert runtime._GRANT_OR_CONNECT_RE.search("Открой диалог подключения папки")
    assert runtime._GRANT_OR_CONNECT_RE.search("Grant approved for folder")
    # Unusual grant phrasings must NOT satisfy the affirmative launch allowlist.
    for grant_only in (
        "Я подтвердил папку в Яндексе.",
        "Готово, разрешение на диск выдал.",
        "Сделано в диалоге подключения.",
        "Folder scope is ready.",
        "Продолжай.",
    ):
        assert not runtime._LAUNCH_REQUEST_RE.search(grant_only), grant_only
    for affirmative in (
        "Включи запуск задачи.",
        "Теперь включи запуск задачи №42.",
        "Запусти задачу.",
        "Возобнови запуск задачи.",
        "Activate the launch.",
    ):
        assert runtime._LAUNCH_REQUEST_RE.search(affirmative), affirmative


def test_launch_review_redacts_non_owner_bindings_and_surfaces_cancelled_predecessor():
    redacted_text = launch_review(
        task_id=42,
        operation="activate",
        expected_version=3,
        expected_revision=1,
        review={
            "code": "abcdef123456",
            "confirmation": "secret-token",
            "task_title": "Общая задача",
            "plan_digest": "1234567890abcdef",
            "reason": "ready",
            "operations": ["disk.list_folder"],
            "effect_summary": "Активация.",
            "inputs": [],
            "inputs_redacted": True,
            "prerequisites": [],
            "cost_summary": "Без платной модели.",
            "waiting_on": [],
        },
    )
    assert "привязки владельца задачи скрыты" in redacted_text
    assert "secret-token" not in redacted_text

    cancelled_text = launch_review(
        task_id=42,
        operation="activate",
        expected_version=3,
        expected_revision=1,
        review={
            "code": "abcdef123456",
            "confirmation": "secret-token",
            "task_title": "Связанная задача",
            "plan_digest": "1234567890abcdef",
            "reason": "predecessor_cancelled",
            "operations": ["disk.list_folder"],
            "effect_summary": "Активация.",
            "inputs": [],
            "prerequisites": [],
            "cost_summary": "Без платной модели.",
            "waiting_on": [],
        },
    )
    assert "Блокеры: предыдущая задача отменена." in cancelled_text
    assert "Блокеры: отсутствуют." not in cancelled_text


@pytest.mark.parametrize("operation", LAUNCH_OPERATIONS)
def test_launch_review_button_preserves_full_code_and_strips_tokens(operation):
    code = "a1b2c3d4e5f6"
    review = {
        "code": code,
        "confirmation": "secret-signed-t09-token",
        "task_title": "Сверить акты",
        "task_version": 3,
        "plan_revision": 2,
        "plan_digest": "deadbeef12345678",
        "scheduled": False,
        "reason": "ready",
        "operations": ["disk.list_folder"],
        "read_only": True,
        "effect_summary": "После подтверждения задача активируется на один запуск.",
        "inputs": [{"name": "docs", "capability": "yandex_disk.folders.list", "path": "/contracts"}],
        "prerequisites": [{"predecessor_id": 10, "requires": "success", "state": "satisfied"}],
        "cost_summary": "Без платной модели.",
        "payer_required": False,
        "waiting_on": [],
    }
    text = launch_review(task_id=42, operation=operation, expected_version=3, expected_revision=2, review=review)
    assert "secret-signed-t09-token" not in text
    assert "v3" in text and "r2" in text and "deadbeef12345678" in text
    assert "/contracts" in text and "№10" in text and "Без платной модели" in text
    body, options = split_quick_replies(text)
    assert len(options) == 3 and options[1] == "Покажи данные" and options[2] == "Отмена"
    assert options[0].casefold() == launch_confirm_verdict(operation, code)
    assert "…" not in options[0]
    stripped = public_launch_args(
        {"task_id": 42, "operation": operation, "expected_version": 3, "expected_revision": 2, "review": review}
    )
    assert "review" not in stripped and "confirmation" not in str(stripped)


@pytest.mark.asyncio
async def test_runtime_capability_discovery_extends_without_prompt_rewrite(monkeypatch):
    """T12/T13 extend OPERATION_SPECS/CAPABILITIES at runtime with zero prompt changes."""
    custom_op = "crm.deal_contract_review"
    custom_specs = MappingProxyType(
        {
            **OPERATION_SPECS,
            custom_op: OperationSpec(
                operation=custom_op,
                task_kinds=(TaskKind.CRM,),
                inputs=(
                    OperationInputPort("crm_connection", ResourceKind.CRM, Direction.READ, required=True),
                    OperationInputPort(
                        "contract_folder",
                        ResourceKind.DISK_FOLDER,
                        Direction.READ,
                        required=True,
                        capability_operation="disk.list_folder",
                    ),
                ),
                destinations=(),
                requires_connection=True,
                permitted_directions=(Direction.READ,),
            ),
        }
    )
    custom_caps = MappingProxyType(
        {
            **CAPABILITIES,
            "fixture_cloud.folders.list": Capability(
                "yandex_disk",
                ResourceKind.DISK_FOLDER,
                "list_owned_folder",
                pin_kind=PinKind.ACCOUNT,
                task_ports=(TaskPort(TaskKind.DOCUMENTS, "disk.list_folder"),),
            ),
        }
    )

    async def fake_eligible(operation, *, task_kind=None, direction=Direction.READ, operation_specs=None):
        spec = (operation_specs or OPERATION_SPECS).get(operation)
        if spec is None:
            return {
                "operation": operation,
                "readiness": "unsupported_operation",
                "next_action": "unsupported_operation",
                "remedy": "Операция не поддерживается.",
                "required_inputs": [],
                "sources": [],
                "truncated": False,
            }
        if direction == Direction.WRITE and not spec.destinations:
            return {
                "operation": operation,
                "readiness": "read_only",
                "next_action": "read_only_operation",
                "remedy": "Операция поддерживает только чтение.",
                "required_inputs": [],
                "sources": [],
                "truncated": False,
            }
        return {
            "operation": operation,
            "readiness": "missing_required_input",
            "next_action": "connect_account",
            "remedy": "Подключите и выберите папку договоров.",
            "required_inputs": [
                {
                    "name": p.name,
                    "resource_kind": p.resource_kind.value,
                    "direction": p.direction.value,
                    "required": True,
                }
                for p in spec.required_inputs
            ],
            "sources": [
                {
                    "label": "Fixture CRM",
                    "provider": "bitrix24",
                    "resource_kind": ResourceKind.CRM.value,
                    "direction": "read",
                }
            ],
            "truncated": False,
        }

    monkeypatch.setattr(assisted_launch, "OPERATION_SPECS", custom_specs)
    monkeypatch.setattr(assisted_launch, "CAPABILITIES", custom_caps)
    monkeypatch.setattr(assisted_launch, "eligible_operation_resources", fake_eligible)
    # Prompt text does NOT mention the new fixture operation at all.
    assert custom_op not in TASK_SECTION

    result = await task_resource_handoff(operation=custom_op)
    assert result["supported"] is True
    assert result["operation"] == custom_op
    assert result["grants_access"] is False and result["launches_task"] is False
    assert [item["resource_kind"] for item in result["missing_resources"]] == ["disk_folder"]
    assert result["handoff"]["kind"] == "t08_task_resource_picker"

    unsupported = await task_resource_handoff(operation="erp.sync")
    assert unsupported["supported"] is False and unsupported["handoff"] is None
    assert any(item["operation"] == custom_op for item in unsupported["admitted_operations"])

    write_denied = await task_resource_handoff(operation=custom_op, direction="write")
    assert (
        write_denied["supported"] is False
        and write_denied["readiness"] == "read_only"
        and write_denied["handoff"] is None
    )


def test_combined_plan_does_not_assume_first_operation_needs_repair():
    plan = {"steps": [{"operation": "crm.read"}, {"operation": "disk.list_folder"}]}
    assert assisted_launch._infer_operation(None, plan, task_kind=TaskKind.CRM) is None
    plan["steps"].reverse()
    assert assisted_launch._infer_operation(None, plan, task_kind=TaskKind.CRM) is None
    plan["steps"].pop()
    assert assisted_launch._infer_operation(None, plan, task_kind=TaskKind.DOCUMENTS) == "disk.list_folder"
