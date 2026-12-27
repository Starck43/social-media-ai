"""P22-T86. No DB, IO, dispatcher, settings mutation or provider."""

__source_only__ = True

import json
from dataclasses import replace

import pytest
from starlette.datastructures import FormData

from app.integrations.catalog import task_capabilities as catalog
from app.services.execution_plan_contracts import OPERATIONS, ExecutionPlanError, parse_execution_plan
from app.services.task_run_operations import OPERATIONS as HANDLERS
from app.web import task_editor
from tests.shared.execution_plan_payloads import mail_plan


def test_source_command_is_reachable_and_read_only_across_transports():
    from app.agent.tools import TOOL_REGISTRY
    from app.api.v2.tasks import router as api
    from app.web.task_surface import router as web
    from cli.commands.work_tasks import app

    for router in (api, web):
        paths = [route.path for route in router.routes]
        choice = paths.index("/tasks/eligible-sources")
        assert router.routes[choice].methods == {"GET"}
        assert all(index > choice for index, path in enumerate(paths) if path.startswith("/tasks/{task_id}"))
    assert [command.name for command in app.registered_commands].count("sources") == 1
    tool = TOOL_REGISTRY["work_task_sources"]
    assert tool.required_permission == "planner.task.update" and not tool.requires_confirmation


@pytest.mark.parametrize(
    "kind,providers",
    [
        ("manual", set()),
        ("web", set()),
        ("social", {"vk", "telegram", "max"}),
        ("mail", {"mailru_mail", "yandex_mail", "gmail", "custom_mail"}),
        ("documents", {"yandex_disk", "mailru_cloud"}),
        ("crm", {"bitrix24"}),
    ],
)
def test_provider_to_operation_invariants(kind, providers):
    entries = catalog.task_source_ports(catalog.TaskKind(kind))
    assert {cap.provider for _, cap, _ in entries} == providers
    for key, cap, operation in entries:
        assert cap is catalog.CAPABILITIES[key]
        assert cap.direction == catalog.Direction.READ
        assert operation in HANDLERS and cap.handler
        assert OPERATIONS[operation].resource_kind == cap.kind
        assert cap.supports(operation, cap.kind, cap.direction, task_kind=catalog.TaskKind(kind))
        assert not cap.supports(operation, cap.kind, catalog.Direction.WRITE)
    assert not catalog.task_source_ports(catalog.TaskKind(kind), catalog.Direction.WRITE)


def test_same_connector_can_opt_into_more_than_one_kind_without_granting_write():
    kind = catalog.TaskKind
    capability = catalog.CAPABILITIES["gmail.headers.read"]
    second = catalog.TaskPort(kind.DOCUMENTS, "mail.read_headers")
    shared = replace(capability, task_ports=capability.task_ports + (second,))
    for key in (kind.MAIL, kind.DOCUMENTS):
        assert shared.supports(second.operation, capability.kind, catalog.Direction.READ, task_kind=key)
    assert not capability.supports(second.operation, capability.kind, catalog.Direction.READ, task_kind=kind.DOCUMENTS)
    assert not shared.supports(second.operation, catalog.ResourceKind.CRM, catalog.Direction.READ)
    assert not replace(shared, handler=None).supports(second.operation, shared.kind, catalog.Direction.READ)


def test_legacy_social_and_note_defaults_are_only_for_omitted_values():
    kind = catalog.TaskKind
    for default in (kind.SOCIAL, kind.MANUAL):
        assert task_editor.editor_kind({}, default=default) == default
        for supported in ("social", "web", "mail", "crm", "documents", "manual"):
            assert task_editor.editor_kind({"task_type": supported}, default=default) == kind(supported)
        for unsupported in ("", "other", "MAIL", "local_gateway", None):
            with pytest.raises(ValueError):
                task_editor.editor_kind({"task_type": unsupported}, default=default)
        with pytest.raises(ValueError):
            task_editor.editor_kind(FormData([("task_type", "crm"), ("task_type", "social")]), default=default)


def test_old_mail_plan_remains_valid_but_setup_only_and_wrong_port_never_become_bindings():
    plan = mail_plan(42, "0" * 64)
    parsed = parse_execution_plan(json.dumps(plan))
    assert parsed.bindings[0].selection().kind == catalog.ResourceKind.MAIL_FOLDER
    for capability in ("yandex_disk.folders.list", "external_task.transition.v1", "local_gateway.search", "unknown"):
        plan["bindings"][0]["capability"] = capability
        with pytest.raises(ExecutionPlanError):
            parse_execution_plan(json.dumps(plan))
    # Resource kind alone used to pass the graph. The reserved bot has no
    # handler and cannot be bound to either social operation.
    for operation in ("social.collect", "social.cached"):
        entry = {
            "bindings": [{"name": "bot", "capability": "telegram.bot.read", "resource_id": 1}],
            "steps": [{"name": "read", "operation": operation, "bindings": ["bot"]}],
        }
        with pytest.raises(ExecutionPlanError):
            parse_execution_plan(json.dumps(entry))


def test_dynamic_scope_does_not_acquire_discovery_or_setup_only_handlers():
    social = catalog.dynamic_social_capabilities()
    assert {key for key, _ in social.values()} == {"vk.posts.read", "telegram.session.read"}
    assert all(cap.supports("social.collect", cap.kind, catalog.Direction.READ) for _, cap in social.values())
    assert not catalog.CAPABILITIES["telegram.bot.read"].task_ports
    assert not catalog.CAPABILITIES["external_task.transition.v1"].task_ports


@pytest.mark.parametrize("selection", [{"mode": "api"}, {"mode": "user", "credential_id": 7}])
def test_picker_vk_pin_is_a_lossless_compact_preview_input_not_a_publish_shortcut(selection):
    from app.agent.tools import TOOL_REGISTRY
    from app.integrations.task_resource_pins import VKCredentialPin, parse_credential_pin
    from app.services.execution_plan_contracts import parse_preview_plan
    from app.services.social.vk_access import parse_vk_selection
    from app.services.task_source_eligibility import _binding_pin

    pin = VKCredentialPin(parse_vk_selection(selection))
    wire = _binding_pin(pin)
    assert parse_credential_pin(wire) == pin
    draft = json.dumps(
        {
            "social_plan": {
                "platforms": ["vk"],
                "source_scope": "selected",
                "source_ids": [12],
                "vk_access": wire["selection"],
                "window": {"type": "rolling", "days": 7},
                "trigger": {"type": "once"},
            }
        }
    )
    plan, expanded = parse_preview_plan(draft)
    assert expanded and plan.bindings[0].selection().credential_pin == pin
    assert parse_execution_plan(plan.model_dump_json()) == plan
    with pytest.raises(ExecutionPlanError):
        parse_execution_plan(draft)
    assert "work_task_sources" in TOOL_REGISTRY["work_task_preview"].parameters["properties"]["plan"]["description"]
    assert "social_plan" in TOOL_REGISTRY["work_task_preview"].description
    assert "expected_revision" in TOOL_REGISTRY["work_task_run"].parameters["properties"]


def test_picker_telegram_grant_retains_its_authorization_revision():
    from app.integrations.task_resource_pins import TelegramGrantPin, parse_credential_pin
    from app.services.task_source_eligibility import _binding_pin

    pin = TelegramGrantPin(51, 9)
    assert parse_credential_pin(_binding_pin(pin)) == pin


def test_account_backed_social_provider_must_declare_each_port_explicitly():
    from app.types import PlatformType

    resource = catalog.ResourceKind.SOCIAL_SOURCE
    read = catalog.Direction.READ
    provider = catalog.Capability(
        "synthetic_social", resource, "synthetic_handler", "oauth2", platform_type=PlatformType.VK
    )
    assert not provider.supports("social.cached", resource, read)
    cached = replace(provider, task_ports=(catalog.TaskPort(catalog.TaskKind.SOCIAL, "social.cached"),))
    assert cached.supports("social.cached", resource, read, task_kind=catalog.TaskKind.SOCIAL)
    assert not cached.supports("social.collect", resource, read)
    assert not cached.supports("social.cached", resource, read, task_kind=catalog.TaskKind.MAIL)
    assert not cached.supports("social.cached", resource, catalog.Direction.WRITE)
    assert not replace(cached, handler=None).supports("social.cached", resource, read)
