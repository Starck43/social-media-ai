"""DB-exempt unit tests for P22-T93 authorized work & calendar sources."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.integrations.bitrix24.crm_read import CrmReadGate
from app.integrations.catalog.task_capabilities import CAPABILITIES, ResourceKind, TaskKind, task_source_ports
from app.integrations.external_tasks.bitrix24 import Bitrix24FixtureAdapter
from app.integrations.external_tasks.contract import ExternalTaskPage, SourceAvailability
from app.integrations.external_tasks.fixtures import FixtureAdapter, FixtureMode
from app.services.execution_plan_contracts import OPERATIONS, parse_execution_plan
from app.services.task_parameters import ParameterError, parse_step_parameters
from app.services.work_sources import (
    MAX_DISCOVERY_LIMIT,
    ExternalWorkReadAdapter,
    WorkDiscoveryFilter,
    WorkSourceAvailability,
    WorkSourceReauthRequired,
    WorkSourceRecordRestricted,
    WorkSourceUnavailable,
    WorkSourceWriteForbidden,
)
from app.web.task_editor import _decode_editor_plan, editor_kind


def test_work_task_capabilities_and_execution_contract():
    assert TaskKind.WORK == "work"
    assert ResourceKind.PLANNER_CALENDAR == "planner_calendar"
    assert ResourceKind.EXTERNAL_WORK == "external_work"
    assert "planner.read_calendar" in OPERATIONS
    assert OPERATIONS["planner.read_calendar"].resource_kind is None

    work_ports = task_source_ports(TaskKind.WORK)
    keys = {key for key, _, _ in work_ports}
    assert {"bitrix24.external_tasks.list", "bitrix24.external_tasks.get"} <= keys
    assert CAPABILITIES["bitrix24.external_tasks.list"].kind == ResourceKind.CRM

    # Existing TaskKind.CRM ports remain unchanged.
    crm_keys = {key for key, _, _ in task_source_ports(TaskKind.CRM)}
    assert "bitrix24.contacts.list" in crm_keys
    assert "bitrix24.external_tasks.list" in crm_keys


def test_planner_read_calendar_parameters_and_editor_roundtrip(monkeypatch):
    params = parse_step_parameters(
        "planner.read_calendar",
        {"scope": "calendar", "query": "  релиз  ", "status": "open", "max_items": 20},
    )
    assert params.scope == "calendar"
    assert params.query == "релиз"
    assert params.max_items == 20

    with pytest.raises(ParameterError):
        parse_step_parameters("planner.read_calendar", {"scope": "mine", "max_items": 51})
    with pytest.raises(ParameterError):
        parse_step_parameters("planner.read_calendar", {"scope": "invalid"})

    plan_json = json.dumps(
        {
            "steps": [
                {
                    "name": "read_work",
                    "operation": "planner.read_calendar",
                    "parameters": {"scope": "calendar", "query": "релиз", "status": "open", "max_items": 20},
                }
            ],
            "trigger": {"type": "once"},
        }
    )
    parsed = parse_execution_plan(plan_json)
    monkeypatch.setattr("app.core.pii.decrypt_pii", lambda raw: raw)
    stored = SimpleNamespace(definition_encrypted=json.dumps({"plan": parsed.model_dump(mode="json")}))
    decoded = _decode_editor_plan(stored)
    assert decoded["task_type"] == "work"
    assert decoded["work_scope"] == "calendar"
    assert decoded["work_query"] == "релиз"
    assert decoded["work_max_items"] == "20"
    assert editor_kind({"task_type": "work"}, default=TaskKind.MANUAL) == TaskKind.WORK


def test_work_discovery_filter_bounds():
    flt = WorkDiscoveryFilter(query="  alpha  ", status="open", cursor="7", limit=MAX_DISCOVERY_LIMIT)
    assert flt.query == "alpha"
    assert flt.limit == 50

    with pytest.raises(ValueError):
        WorkDiscoveryFilter(limit=0)
    with pytest.raises(ValueError):
        WorkDiscoveryFilter(limit=51)


@pytest.mark.asyncio
async def test_external_work_read_adapter_fixture_bounds_and_write_refusal():
    fixture = Bitrix24FixtureAdapter(tenant_id=1, connection_id=10, actor_id=2)
    reader = ExternalWorkReadAdapter(
        provider_id="bitrix24",
        adapter=fixture,
        crm_gate=CrmReadGate(released=True, fixture_only=True),
    )

    # Read-only bounded paging
    p1 = await reader.discover(None, tenant_id=1, actor_id=2, connection_id=10, filters=WorkDiscoveryFilter(limit=1))
    assert p1.availability == WorkSourceAvailability.AVAILABLE
    assert p1.evidence == "fixture"
    assert [item.external_id for item in p1.items] == ["7"]
    assert p1.truncated is True and p1.next_cursor == "8"

    p2 = await reader.discover(
        None,
        tenant_id=1,
        actor_id=2,
        connection_id=10,
        filters=WorkDiscoveryFilter(cursor=p1.next_cursor, limit=1),
    )
    assert [item.external_id for item in p2.items] == ["8"]
    assert p2.truncated is False

    # External writes/transitions are strictly forbidden and never invoke upstream adapter.
    with pytest.raises(WorkSourceWriteForbidden):
        await reader.transition("7", "close")
    assert fixture.attempts == []

    # Missing/restricted upstream item fails closed instead of empty success.
    with pytest.raises(WorkSourceRecordRestricted):
        await reader.get_record(None, tenant_id=1, actor_id=2, connection_id=10, external_id="999")


@pytest.mark.asyncio
async def test_external_work_read_adapter_gate_and_reauth_fail_closed():
    fixture = Bitrix24FixtureAdapter(tenant_id=1, connection_id=10, actor_id=2)
    closed_reader = ExternalWorkReadAdapter(
        provider_id="bitrix24",
        adapter=fixture,
        crm_gate=CrmReadGate(released=False, fixture_only=True),
    )
    with pytest.raises(WorkSourceUnavailable) as exc_info:
        await closed_reader.discover(None, tenant_id=1, actor_id=2, connection_id=10)
    assert exc_info.value.availability == WorkSourceAvailability.PROVIDER_DISABLED
    assert fixture.reads == 0

    unavail_fixture = FixtureAdapter(mode=FixtureMode.UNAVAILABLE)
    unavail_reader = ExternalWorkReadAdapter(provider_id="jira_cloud", adapter=unavail_fixture)
    with pytest.raises(WorkSourceUnavailable) as unavail_exc:
        await unavail_reader.discover(None, tenant_id=1, actor_id=2, connection_id=10)
    assert unavail_exc.value.availability == WorkSourceAvailability.UNAVAILABLE

    class _ReauthAdapter:
        evidence = "fixture"

        async def list_tasks(self, connection_id: int, cursor: str | None = None, limit: int = 50):
            return ExternalTaskPage(items=(), availability=SourceAvailability.REAUTH_REQUIRED)

    jira_reader = ExternalWorkReadAdapter(provider_id="jira_cloud", adapter=_ReauthAdapter())
    with pytest.raises(WorkSourceReauthRequired) as reauth_exc:
        await jira_reader.discover(None, tenant_id=1, actor_id=2, connection_id=10)
    assert reauth_exc.value.availability == WorkSourceAvailability.REAUTH_REQUIRED
    assert SourceAvailability.REAUTH_REQUIRED.value == reauth_exc.value.availability.value
