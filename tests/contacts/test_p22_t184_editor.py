"""Explicit actor-approved profile grant selection through the canonical mail editor."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from starlette.datastructures import FormData

from app.core.config import settings
from app.core.pii import encrypt_pii
from app.services import task_contact_evidence, task_editor_drafts, task_run_correspondence
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.web import task_editor, task_surface

GRANT = "12345678-1234-4234-8234-123456789abc"


@pytest.fixture
def actor(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "CONTACT_PROFILE_SHARING_ENABLED", True)
    monkeypatch.setattr(task_editor, "_allowed", lambda *_: True)
    scope = AsyncMock(return_value=[{"id": 6, "pin": "a" * 64, "history_pin": "b" * 64}])
    validate = AsyncMock()
    monkeypatch.setattr(task_run_correspondence, "account_scope", scope)
    monkeypatch.setattr(task_contact_evidence, "validate_plan_contact_grants", validate)
    return scope, validate


def _form(*, selected=True, marker=True, triage=False):
    items = [("task_type", "mail"), ("mail_connection_ids", "6"), ("mail_select", "selected")]
    if marker:
        items.append(("mail_grants_present", "yes"))
    if selected:
        items.append(("mail_grant_refs", GRANT))
    if triage:
        items.append(("mail_scenario_id", "17"))
    return FormData(items)


@pytest.mark.asyncio
@pytest.mark.parametrize("triage", [False, True])
async def test_mail_editor_adds_only_explicitly_selected_ref_and_roundtrips(actor, triage):
    scope, validate = actor
    session = object()
    identity = (1, 2, "owner")
    plan, _ = await task_editor.mail_plan(session, identity, _form(triage=triage))
    expected = ["messages.read_connected", "messages.group_by_sender"]
    if triage:
        expected.append("messages.triage")
    assert [step["operation"] for step in plan["steps"]] == [*expected, "contacts.adopt_profiles"]
    assert plan["steps"][-1] == {
        "name": "adopt",
        "operation": "contacts.adopt_profiles",
        "inputs": {"messages": ["read"]},
        "parameters": {"grant_refs": [GRANT]},
    }
    assert scope.await_args.kwargs == {"direct_mail_only": True}
    validate.assert_awaited_once()
    assert validate.await_args.args[:2] == (session, identity)
    assert validate.await_args.args[3].parameters == {"grant_refs": [GRANT]}
    stored = SimpleNamespace(definition_encrypted=encrypt_pii(json.dumps({"plan": plan})))
    decoded = task_editor._decode_editor_plan(stored)
    assert decoded["mail_grant_refs"] == [GRANT]
    assert decoded["mail_connection_ids"] == ["6"]
    rebuilt, _ = await task_editor.mail_plan(session, identity, {**decoded, "mail_grants_present": "yes"})
    assert parse_execution_plan(json.dumps(rebuilt)) == parse_execution_plan(json.dumps(plan))


@pytest.mark.asyncio
async def test_empty_selection_preserves_existing_mail_workflow(actor):
    scope, validate = actor
    plan, _ = await task_editor.mail_plan(object(), (1, 2, "owner"), _form(selected=False))
    assert [step["operation"] for step in plan["steps"]] == [
        "messages.read_connected",
        "messages.group_by_sender",
    ]
    assert scope.await_args.kwargs == {}
    validate.assert_not_awaited()


@pytest.mark.asyncio
async def test_flag_off_or_missing_explicit_marker_refuses_grant(actor, monkeypatch):
    scope, validate = actor
    with pytest.raises(ExecutionPlanError, match="sink_unavailable"):
        await task_editor.mail_plan(object(), (1, 2, "owner"), _form(marker=False))
    monkeypatch.setattr(settings, "CONTACT_PROFILE_SHARING_ENABLED", False)
    with pytest.raises(ExecutionPlanError, match="sink_unavailable"):
        await task_editor.mail_plan(object(), (1, 2, "owner"), _form())
    scope.assert_not_awaited()
    validate.assert_not_awaited()


@pytest.mark.asyncio
async def test_mismatched_scope_or_foreign_grant_refused_before_plan_return(actor):
    scope, validate = actor
    scope.side_effect = ExecutionPlanError("sink_unavailable")
    with pytest.raises(ExecutionPlanError, match="sink_unavailable"):
        await task_editor.mail_plan(object(), (1, 2, "owner"), _form())
    validate.assert_not_awaited()
    scope.side_effect = None
    validate.side_effect = ExecutionPlanError("sink_unavailable")
    with pytest.raises(ExecutionPlanError, match="sink_unavailable"):
        await task_editor.mail_plan(object(), (1, 2, "owner"), _form())


def test_form_roundtrip_preserves_refs_but_agent_draft_does_not():
    form = _form()
    assert task_surface._form_values(form)["mail_grant_refs"] == [GRANT]
    fields = task_editor_drafts.clean_fields(form)
    assert "mail_grant_refs" not in fields and "mail_grants_present" not in fields
    assert GRANT not in str(fields)


@pytest.mark.asyncio
async def test_existing_adoption_plan_cannot_be_silently_replaced(actor, monkeypatch):
    plan, _ = await task_editor.mail_plan(object(), (1, 2, "owner"), _form())
    stored = SimpleNamespace(definition_encrypted=encrypt_pii(json.dumps({"plan": plan})))
    monkeypatch.setattr(task_editor.task_service, "action_actor", AsyncMock(return_value=(1, 2, "owner")))
    monkeypatch.setattr(task_editor.execution_plan_service, "_revision", AsyncMock(return_value=stored))
    build = AsyncMock()
    monkeypatch.setattr(task_editor, "editor_plan", build)
    with pytest.raises(ExecutionPlanError, match="sink_unavailable"):
        await task_editor.prepare_plan(object(), SimpleNamespace(id=5, version=3), _form(marker=False))
    build.assert_not_awaited()


@pytest.mark.asyncio
async def test_custom_multistep_adoption_plan_is_not_replaced(actor, monkeypatch):
    plan, _ = await task_editor.mail_plan(object(), (1, 2, "owner"), _form())
    steps = plan["steps"]
    steps[1], steps[2] = steps[2], steps[1]
    stored = SimpleNamespace(definition_encrypted=encrypt_pii(json.dumps({"plan": plan})))
    monkeypatch.setattr(task_editor.task_service, "action_actor", AsyncMock(return_value=(1, 2, "owner")))
    monkeypatch.setattr(task_editor.execution_plan_service, "_revision", AsyncMock(return_value=stored))
    build = AsyncMock()
    monkeypatch.setattr(task_editor, "editor_plan", build)
    with pytest.raises(ValueError, match="unsupported_editor_plan"):
        await task_editor.prepare_plan(object(), SimpleNamespace(id=5, version=3), _form())
    build.assert_not_awaited()


@pytest.mark.asyncio
async def test_foreign_or_stale_saved_grant_projects_only_coarse_plan(actor, monkeypatch):
    _, validate = actor
    plan, _ = await task_editor.mail_plan(object(), (1, 2, "owner"), _form())
    stored = SimpleNamespace(definition_encrypted=encrypt_pii(json.dumps({"plan": plan})))
    monkeypatch.setattr(task_editor.execution_plan_service, "_revision", AsyncMock(return_value=stored))
    validate.side_effect = ExecutionPlanError("sink_unavailable")
    coarse, sources = await task_editor.read_editor_plan(
        object(), SimpleNamespace(id=5), identity=(1, 99, "owner"), detail=True
    )
    assert coarse["plan_readonly"] == "yes"
    assert "mail_grant_refs" not in coarse and GRANT not in str(coarse)
    assert sources == []
