"""Canonical plan and writer entry point with synthetic F2 and DB boundaries."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import task_run_operations, task_run_worker
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.task_contact_evidence import validate_plan_contact_grants
from app.services.task_run_admission import validate_admissible_plan

GRANT = "12345678-1234-4234-8234-123456789abc"


def _payload():
    return {
        "steps": [
            {
                "name": "read",
                "operation": "messages.read_connected",
                "account_scope": "selected",
                "connection_ids": [6],
            },
            {
                "name": "adopt",
                "operation": "contacts.adopt_profiles",
                "inputs": {"messages": ["read"]},
                "parameters": {"grant_refs": [GRANT]},
            },
        ],
        "bindings": [],
        "trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "Europe/Moscow"},
    }


def _plan():
    return parse_execution_plan(json.dumps(_payload()))


def _resolved(**updates):
    return {
        "grant_id": GRANT,
        "message_id": 7,
        "connection_id": 6,
        "account_pin": "a" * 64,
        "history_pin": "b" * 64,
        **updates,
    }


def test_plan_only_keeps_opaque_refs_and_requires_selected_reader():
    raw = _payload()
    plan = _plan()
    assert plan.steps[-1].parameters == {"grant_refs": [GRANT]}
    assert "message_id" not in plan.model_dump_json()
    raw["steps"][0].pop("connection_ids")
    raw["steps"][0]["account_scope"] = "all_connected"
    with pytest.raises((ExecutionPlanError, ValueError)):
        parse_execution_plan(json.dumps(raw))


@pytest.mark.parametrize(
    "parameters",
    [None, {}, {"grant_refs": [13]}, {"grant_refs": [GRANT], "message_id": 7}, {"grant_refs": [GRANT, GRANT]}],
)
def test_compiler_refuses_missing_or_private_parameters(parameters):
    raw = _payload()
    raw["steps"][-1]["parameters"] = parameters
    with pytest.raises((ExecutionPlanError, ValueError)):
        parse_execution_plan(json.dumps(raw))


def test_runtime_admission_flag_default_off(monkeypatch):
    monkeypatch.setattr(task_run_worker, "settings", SimpleNamespace(CONTACT_PROFILE_SHARING_ENABLED=False))
    with pytest.raises(ExecutionPlanError, match="sink_unavailable"):
        validate_admissible_plan(_plan())
    monkeypatch.setattr(task_run_worker, "settings", SimpleNamespace(CONTACT_PROFILE_SHARING_ENABLED=True))
    validate_admissible_plan(_plan())


@pytest.mark.asyncio
async def test_publication_checks_grant_provenance_not_raw_refs(monkeypatch):
    from app.core import config
    from app.services import task_run_correspondence
    from app.services.contacts import shared_profiles

    monkeypatch.setattr(config, "settings", SimpleNamespace(CONTACT_PROFILE_SHARING_ENABLED=True))
    scope = AsyncMock(return_value=[{"id": 6, "pin": "a" * 64, "history_pin": "b" * 64}])
    resolver = AsyncMock(return_value=_resolved())
    monkeypatch.setattr(task_run_correspondence, "account_scope", scope)
    monkeypatch.setattr(shared_profiles, "resolve_shared_contact_profile", resolver)
    plan = _plan()
    session = object()
    monkeypatch.setattr(config, "settings", SimpleNamespace(CONTACT_PROFILE_SHARING_ENABLED=False))
    with pytest.raises(ExecutionPlanError, match="sink_unavailable"):
        await validate_plan_contact_grants(session, (1, 2, "owner"), plan, plan.steps[-1])
    resolver.assert_not_awaited()
    monkeypatch.setattr(config, "settings", SimpleNamespace(CONTACT_PROFILE_SHARING_ENABLED=True))
    await validate_plan_contact_grants(session, (1, 2, "owner"), plan, plan.steps[-1])
    resolver.assert_awaited_once_with(session, grant_id=GRANT, expected_workspace_id=1, expected_principal_id=2)
    scope.assert_awaited_once_with(session, 1, 2, plan.steps[0], direct_mail_only=True)
    resolver.return_value = _resolved(history_pin="c" * 64)
    with pytest.raises(ExecutionPlanError, match="sink_unavailable"):
        await validate_plan_contact_grants(session, (1, 2, "owner"), plan, plan.steps[-1])


@pytest.mark.asyncio
async def test_worker_fences_revision_and_claim_before_grant_writer(monkeypatch):
    from app.core import pii
    from app.services import task_run_admission, task_run_correspondence
    from app.services.contacts import shared_profiles
    from app.services.task_execution_plans import execution_plan_service

    monkeypatch.setattr(task_run_operations, "settings", SimpleNamespace(CONTACT_PROFILE_SHARING_ENABLED=True))
    plan = _plan()
    run = SimpleNamespace(
        id=4,
        tenant_id=1,
        principal_id=2,
        task_id=3,
        revision=5,
        job_id=10,
        result={"steps": {"read": {"status": "done", "count": 1}}},
        admitted_inputs_encrypted="synthetic",
    )
    context = task_run_worker.StepContext(
        4, 1, 2, None, datetime.now(timezone.utc), {}, plan, 10, input_producers={"messages": ("read",)}
    )
    snapshot = {
        "plan": plan.model_dump(mode="json"),
        "correspondence_accounts": {"read": [{"id": 6, "pin": "a" * 64, "history_pin": "b" * 64}]},
    }
    monkeypatch.setattr(pii, "decrypt_pii", lambda _: json.dumps(snapshot))
    task = SimpleNamespace(id=3, status="in_progress")
    locked = AsyncMock(return_value=run)
    monkeypatch.setattr(task_run_worker, "_locked_run", locked)
    monkeypatch.setattr(task_run_admission, "authorize_task_run", AsyncMock(return_value=task))
    rev = AsyncMock(return_value=SimpleNamespace(revision=4))
    monkeypatch.setattr(execution_plan_service, "_revision", rev)
    resolver = AsyncMock(return_value=_resolved())
    writer = AsyncMock(return_value={"status": "applied", "grant_id": GRANT, "contact_id": 999})
    monkeypatch.setattr(shared_profiles, "resolve_shared_contact_profile", resolver)
    monkeypatch.setattr(shared_profiles, "apply_shared_contact_profile", writer)
    session = SimpleNamespace(scalar=AsyncMock(return_value=run))
    args = (session, context, plan.steps[-1], {"messages": ([[6, 7, 9]],)}, ())
    locked.side_effect = PermissionError("task_claim_required")
    with pytest.raises(PermissionError, match="task_claim_required"):
        await task_run_operations.adopt_contact_profiles(*args)
    resolver.assert_not_awaited()
    writer.assert_not_awaited()
    locked.side_effect = None
    with pytest.raises(task_run_worker.TaskRunStopped, match="task_authorization_lost"):
        await task_run_operations.adopt_contact_profiles(*args)
    resolver.assert_not_awaited()
    writer.assert_not_awaited()
    rev.return_value = SimpleNamespace(revision=5)
    scope = AsyncMock(return_value=[{"id": 6, "pin": "a" * 64, "history_pin": "c" * 64}])
    monkeypatch.setattr(task_run_correspondence, "account_scope", scope)
    with pytest.raises(task_run_worker.TaskRunStopped, match="contact_evidence_unavailable"):
        await task_run_operations.adopt_contact_profiles(*args)
    resolver.assert_not_awaited()
    writer.assert_not_awaited()
    scope.return_value = [{"id": 6, "pin": "a" * 64, "history_pin": "b" * 64}]
    result = await task_run_operations.adopt_contact_profiles(*args)
    assert result.output == []
    assert result.count == 1
    assert not result.links and not result.references
    writer.assert_awaited_once()
    assert writer.await_args.kwargs["expected_message_id"] == 7
    assert writer.await_args.kwargs["run_id"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [
        [],
        [{"id": 8, "pin": "c" * 64}],
        [{"id": 8, "pin": "c" * 64, "history_pin": "d" * 64, "vk_history_grant": "legacy"}],
        [{"id": 8, "pin": "c" * 64, "history_pin": "invalid"}],
    ],
)
async def test_mixed_selected_set_never_reaches_grant_resolver(monkeypatch, extra):
    from app.core import config
    from app.services import task_run_correspondence
    from app.services.contacts import shared_profiles

    raw = _payload()
    raw["steps"][0]["connection_ids"].append(8)
    plan = parse_execution_plan(json.dumps(raw))
    monkeypatch.setattr(config, "settings", SimpleNamespace(CONTACT_PROFILE_SHARING_ENABLED=True))
    scope = AsyncMock(return_value=[{"id": 6, "pin": "a" * 64, "history_pin": "b" * 64}, *extra])
    resolver = AsyncMock(return_value=_resolved())
    monkeypatch.setattr(task_run_correspondence, "account_scope", scope)
    monkeypatch.setattr(shared_profiles, "resolve_shared_contact_profile", resolver)
    with pytest.raises(ExecutionPlanError, match="sink_unavailable"):
        await validate_plan_contact_grants(object(), (1, 2, "owner"), plan, plan.steps[-1])
    resolver.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["unpinned", "telegram"])
async def test_direct_mail_scope_refuses_mixed_provider_but_generic_scope_still_works(kind):
    from app.integrations.catalog import CATALOG_VERSION
    from app.services.task_run_correspondence import account_scope

    def account(account_id, provider, auth_method, history):
        key = f"synthetic{account_id}@example.invalid"
        config = {"imap_folders": ["INBOX"], "account_login": key}
        if history is not None:
            config["history_intake"] = {
                "active": True,
                "owner_user_id": 2,
                "account_key": key,
                "grant_id": GRANT,
                **history,
            }
        return SimpleNamespace(
            tenant_id=1,
            id=account_id,
            owner_user_id=2,
            provider_id=provider,
            auth_method=auth_method,
            account_key=key,
            schema_version=CATALOG_VERSION,
            config=config,
        )

    good = account(6, "mailru_mail", "app_password", {"folders": ["INBOX"]})
    mixed = (
        account(8, "mailru_mail", "app_password", None)
        if kind == "unpinned"
        else account(8, "telegram", "bot_token", {"chat_id": -9})
    )
    session = SimpleNamespace(scalars=AsyncMock(return_value=[good, mixed]))
    step = SimpleNamespace(account_scope="selected", connection_ids=[6, 8])
    assert {row["id"] for row in await account_scope(session, 1, 2, step)} == {6, 8}
    with pytest.raises(ExecutionPlanError, match="sink_unavailable"):
        await account_scope(session, 1, 2, step, direct_mail_only=True)


@pytest.mark.asyncio
async def test_adoption_first_workspace_authorization_requires_write_lock(monkeypatch):
    from app.types import ActionType

    class StopAfterFirstLock(Exception):
        pass

    actor = AsyncMock(side_effect=StopAfterFirstLock())
    monkeypatch.setattr(task_run_worker.task_service, "_actor", actor)
    run = SimpleNamespace(principal_id=2)
    session = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(id=2, is_active=True)))
    plan = _plan()
    with pytest.raises(StopAfterFirstLock):
        await task_run_worker._authorize_step(session, run, plan, plan.steps[-1], {})
    actor.assert_awaited_once_with(session, ActionType.UPDATE, member_channel="web")
    actor.reset_mock()
    with pytest.raises(StopAfterFirstLock):
        await task_run_worker._authorize_step(session, run, plan, plan.steps[0], {})
    actor.assert_awaited_once_with(session, ActionType.VIEW, member_channel="web")
