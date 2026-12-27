"""P22-T75 R1 steps 2-3: CRM read capabilities, gate, paging, budget, crm.* parameters, template seed (no DB)."""

import asyncio
import importlib.util
from pathlib import Path

import pytest

from app.integrations.bitrix24.crm_read import (
    READ_OPERATIONS,
    CrmReader,
    CrmReadError,
    CrmReadGate,
    RequestBudget,
    resolve_gate,
)
from app.integrations.catalog.task_capabilities import (
    CAPABILITIES,
    Direction,
    PinKind,
    ResourceKind,
    connector_product_capabilities,
)
from app.services.task_parameters import CRM_VARIABLES, ParameterError, parse_crm_parameters

_MIG = Path(__file__).resolve().parents[2] / "tests/fixtures/historical/versions" / "p22t75_crm_contacts_template.py"
_OPEN = CrmReadGate(released=True)


class _Service:
    def __init__(self, body):
        self.body, self.calls = body, []

    async def call_method(self, **kwargs):
        self.calls.append(kwargs)
        return self.body


def _read(service, op="contacts.list", gate=_OPEN, budget=None, **kw):
    reader = CrmReader(service, gate=gate, budget=budget)
    return asyncio.run(reader.read(op, tenant_id=1, actor_id=2, connection_id=kw.pop("connection_id", 3), **kw))


def test_catalog_declares_seven_read_capabilities_with_crm_kinds():
    crm = {k: v for k, v in CAPABILITIES.items() if v.kind == ResourceKind.CRM}
    write = crm.pop("external_task.transition.v1")
    assert write.provider == "bitrix24"
    assert (write.direction, write.pin_kind, write.handler) == (Direction.WRITE, PinKind.CONNECTION, None)
    ids = set(crm)
    assert ids == {f"bitrix24.{k}" for k in READ_OPERATIONS}
    assert len(ids) == 7
    for key in ids:
        cap = CAPABILITIES[key]
        assert (cap.direction, cap.pin_kind, cap.handler) == (Direction.READ, PinKind.CONNECTION, "crm_read")
    assert connector_product_capabilities("bitrix24") == ()


def test_gate_fails_closed():
    assert resolve_gate({}) == CrmReadGate()
    assert resolve_gate({"CRM_READ_RELEASED": "maybe"}).released is False
    gate = resolve_gate({"CRM_READ_RELEASED": "true", "CRM_READ_FIXTURE_ONLY": "1"})
    assert gate.permitted and gate.evidence == "fixture"
    service = _Service({"result": []})
    with pytest.raises(CrmReadError, match="crm_read_not_released"):
        _read(service, gate=CrmReadGate())
    assert service.calls == []


def test_list_sends_flat_form_keys_and_watermark_only_on_last_page():
    rows = [
        {"ID": "1", "DATE_MODIFY": "2026-01-02T10:00:00+03:00", "UF_SECRET": "x"},
        {"ID": "2", "DATE_MODIFY": "2026-01-05T10:00:00+03:00"},
    ]
    service = _Service({"result": rows, "next": 50})
    page = _read(service, cursor="50", since="2026-01-01T00:00:00+03:00", flt={"TYPE_ID": "CLIENT"})
    call = service.calls[0]
    params = call["params"]
    assert call["method_name"] == "crm.contact.list"
    assert params["start"] == 50 and params["order[ID]"] == "ASC"
    assert params["filter[>DATE_MODIFY]"] == "2026-01-01T00:00:00+03:00" and params["filter[TYPE_ID]"] == "CLIENT"
    assert params["select[0]"] == "ID" and "select[]" not in params
    assert all(not isinstance(v, (dict, list)) for v in params.values())
    assert "UF_SECRET" not in page.items[0]
    assert (page.next_cursor, page.watermark, page.seen) == ("50", None, "2026-01-05T10:00:00+03:00")
    last = _read(_Service({"result": rows[:1]}), cursor="50", carry=page.seen)
    assert last.next_cursor is None and last.watermark == "2026-01-05T10:00:00+03:00"


def test_naive_watermark_does_not_crash_comparison():
    rows = [{"ID": "1", "DATE_MODIFY": "2026-01-02T10:00:00+03:00"}]
    page = _read(_Service({"result": rows}), since="2026-01-01T00:00:00")
    assert page.watermark == "2026-01-02T10:00:00+03:00"


def test_evidence_is_fixture_unless_the_real_adapter_claims_live():
    body = {"result": []}
    assert _read(_Service(body)).evidence == "fixture"
    reader = CrmReader(_Service(body), gate=_OPEN, live=True)
    page = asyncio.run(reader.read("deals.list", tenant_id=1, actor_id=2, connection_id=3))
    assert page.evidence == "live"
    both = CrmReader(_Service(body), gate=CrmReadGate(released=True, fixture_only=True), live=True)
    assert asyncio.run(both.read("deals.list", tenant_id=1, actor_id=2, connection_id=3)).evidence == "fixture"


def test_bad_cursor_watermark_and_missing_query_are_refused_before_any_call():
    service = _Service({"result": []})
    for kw, code in (
        ({"cursor": "-1"}, "invalid_cursor"),
        ({"cursor": "abc"}, "invalid_cursor"),
        ({"since": "yesterday"}, "invalid_watermark"),
    ):
        with pytest.raises(CrmReadError, match=code):
            _read(service, **kw)
    with pytest.raises(CrmReadError, match="query_required"):
        _read(service, op="contacts.search")
    assert service.calls == []


def test_get_and_task_shapes():
    deal = _read(_Service({"result": {"ID": "7", "TITLE": "D", "UF_X": "s"}}), op="deals.get", entity_id=7)
    assert deal.items == ({"ID": "7", "TITLE": "D"},) and deal.next_cursor is None
    tasks = _read(_Service({"result": {"tasks": [{"id": "9"}]}, "next": 50}), op="external_tasks.list")
    assert tasks.items == ({"id": "9"},) and tasks.next_cursor == "50"
    one = _Service({"result": {"task": {"id": "9"}}})
    assert _read(one, op="external_tasks.get", entity_id="9").items == ({"id": "9"},)
    assert one.calls[0]["params"] == {"taskId": 9}
    with pytest.raises(CrmReadError, match="invalid_entity_id"):
        _read(one, op="contacts.get", entity_id="x")
    with pytest.raises(CrmReadError, match="unexpected_response"):
        _read(_Service({"result": "oops"}))


def test_request_budget_is_per_connection():
    budget, service = RequestBudget(limit=2), _Service({"result": []})
    _read(service, budget=budget, connection_id=1)
    _read(service, budget=budget, connection_id=1)
    _read(service, budget=budget, connection_id=2)
    with pytest.raises(CrmReadError, match="request_budget_exhausted"):
        _read(service, budget=budget, connection_id=1)
    assert len(service.calls) == 3


def test_crm_read_is_wired_into_execution_plan_operations_and_parameter_models():
    from app.services.execution_plan_contracts import OPERATIONS
    from app.services.task_parameters import CRM_PARAMETER_MODELS, PARAMETER_MODELS

    assert "crm.read" in CRM_PARAMETER_MODELS and "crm.read" in PARAMETER_MODELS
    assert "crm.read" in OPERATIONS and OPERATIONS["crm.read"].resource_kind == ResourceKind.CRM
    assert OPERATIONS["crm.read"].llm is False
    assert set(PARAMETER_MODELS) == set(OPERATIONS)


def test_bool_filters_normalized_carry_validated_and_tasks_get_uses_changed_date():
    service = _Service({"result": []})
    _read(service, flt={"OPENED": True, "CLOSED": False, "TYPE_ID": "CLIENT"})
    params = service.calls[0]["params"]
    assert params["filter[OPENED]"] == "1"
    assert params["filter[CLOSED]"] == "0"
    assert params["filter[TYPE_ID]"] == "CLIENT"

    service_bad = _Service({"result": []})
    with pytest.raises(CrmReadError, match="invalid_watermark"):
        _read(service_bad, carry="not-a-timestamp")
    assert service_bad.calls == []

    task_one = _Service(
        {
            "result": {
                "task": {
                    "ID": "9",
                    "TITLE": "Check portal",
                    "CHANGED_DATE": "2026-12-10T11:22:33+03:00",
                    "DATE_MODIFY": "2026-12-11T00:00:00+03:00",
                }
            }
        }
    )
    page = _read(task_one, op="external_tasks.get", entity_id=9)
    assert page.watermark == "2026-12-10T11:22:33+03:00"
    assert "DATE_MODIFY" not in page.items[0]


def test_connection_pin_round_trips_and_binding_migration_chains_from_template():
    from types import SimpleNamespace

    from app.integrations.task_resource_pins import PIN_TYPES, WorkspaceConnectionPin, parse_credential_pin
    from app.services.task_parameters import crm_parameters_from_scenario

    row = SimpleNamespace(
        tenant_id=1, id=42, owner_user_id=7, provider_id="bitrix24", auth_method="oauth2", account_key="p.bitrix24.ru"
    )
    pin = WorkspaceConnectionPin.from_connection(row)
    assert PIN_TYPES[PinKind.CONNECTION] is WorkspaceConnectionPin
    assert parse_credential_pin({"kind": "connection", "digest": pin.digest}) == pin

    params = crm_parameters_from_scenario(
        {"crm": {"entity_kind": "contact", "dedup_key": "email", "destination": "contact_core", "dry_run": True}},
        connection_id=42,
    )
    assert params.connection == 42 and params.dedup_key == "email" and params.dry_run is True

    mig_path = _MIG.parent / "p22t75_crm_binding_kind.py"
    spec = importlib.util.spec_from_file_location("p22t75_bind", mig_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.down_revision == "p22t75_crm_contacts_template"
    assert "'crm'" in mod._NEW and "'crm'" not in mod._OLD


def test_crm_parameters_typed_defaults_and_refusals():
    ok = parse_crm_parameters({"connection": 3, "entity_kind": "contact", "destination": "contact_core"})
    assert ok.dry_run is True and ok.dedup_key == "external_id" and ok.filter == {}
    assert len(CRM_VARIABLES) == 8 and "crm.dry_run" in CRM_VARIABLES
    bad = (
        {"connection": 3, "entity_kind": "deal", "destination": "contact_core"},
        {"connection": 3, "entity_kind": "company"},
        {"connection": 0, "entity_kind": "contact"},
        {"connection": 3, "entity_kind": "contact", "token": "x"},
        {"connection": 3, "entity_kind": "contact", "dry_run": "no"},
        {"connection": 3, "entity_kind": "contact", "watermark": "yesterday"},
    )
    for raw in bad:
        with pytest.raises(ParameterError):
            parse_crm_parameters(raw)


def test_template_migration_is_a_dry_run_dedup_seed_on_the_task_type_head():
    spec = importlib.util.spec_from_file_location("p22t75_tpl", _MIG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.down_revision == "p22t75_crm_task_type"
    tpl = mod._TEMPLATE
    assert tpl["task_type"] == "crm" and tpl["is_active"] is True
    crm = tpl["scope"]["crm"]
    assert crm["dry_run"] is True and crm["dedup_key"] == "email" and crm["destination"] == "contact_core"
    assert "connection" not in crm
    # the stored defaults must satisfy the typed parameter contract once a connection is chosen
    parse_crm_parameters({**crm, "connection": 1})
