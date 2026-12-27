"""P22-T75 R1: `crm` task type enum, connector gate and migration shape (no DB)."""

import importlib.util
from pathlib import Path

from app.integrations.catalog.crm_gate import creatable_task_types
from app.types.enums.analysis_types import ScenarioTaskType

_MIGRATION = Path(__file__).resolve().parents[2] / "tests/fixtures/historical/versions" / "p22t75_crm_task_type.py"


def test_crm_is_a_scenario_task_type_with_label():
    assert ScenarioTaskType.CRM.value == "crm"
    assert ScenarioTaskType.normalize("CRM") == "crm"
    assert ScenarioTaskType.CRM.label
    assert ScenarioTaskType.values()[:4] == ("social", "mail", "documents", "general")


def test_crm_hidden_without_connector_and_other_types_unchanged():
    assert creatable_task_types([]) == ("social", "mail", "documents", "general")
    assert creatable_task_types(["gmail", "vk"]) == ("social", "mail", "documents", "general")
    assert creatable_task_types(None) == ("social", "mail", "documents", "general")


def test_crm_offered_with_bitrix24_connection():
    assert creatable_task_types(["gmail", "Bitrix24"]) == ("social", "mail", "documents", "general", "crm")


def test_migration_extends_both_checks_and_refuses_downgrade_with_rows():
    spec = importlib.util.spec_from_file_location("p22t75_mig", _MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "p22t75_crm_task_type"
    assert {name for _t, name in mod._TABLES} == {"ck_agent_scenarios_task_type", "ck_scenario_templates_task_type"}
    assert "'crm'" in mod._NEW and "'crm'" not in mod._OLD
    assert "Refusing downgrade" in _MIGRATION.read_text()


# --- reachability: the gate is enforced on every creation surface -------------------------------------------

import asyncio
from types import SimpleNamespace

import pytest

from app.integrations.catalog import crm_gate
from app.services.ai.scenario_prompt_composer import build_deterministic_prompt
from app.web import scenarios as web_scenarios


def _request(user_id=7, tenant_id=3):
    return SimpleNamespace(state=SimpleNamespace(web_user=SimpleNamespace(id=user_id), tenant_id=tenant_id))


def _patch_providers(monkeypatch, providers):
    async def fake(tenant_id, actor_id):
        assert (tenant_id, actor_id) == (3, 7)
        return list(providers)

    monkeypatch.setattr(crm_gate, "connected_provider_ids", fake)


def test_web_offer_list_follows_connection(monkeypatch):
    _patch_providers(monkeypatch, [])
    assert "crm" not in asyncio.run(web_scenarios._creatable_task_types(_request()))
    _patch_providers(monkeypatch, ["bitrix24"])
    assert "crm" in asyncio.run(web_scenarios._creatable_task_types(_request()))


def test_web_post_rejects_crm_without_connector_and_accepts_with_it():
    form = {"task_type": "crm", "name": "x"}
    without = crm_gate.creatable_task_types([])
    with pytest.raises(ValueError):
        web_scenarios._draft_from_form(form, allowed_task_types=without)
    draft, _note = web_scenarios._draft_from_form(form, allowed_task_types=crm_gate.creatable_task_types(["bitrix24"]))
    assert draft.task_type == "crm"
    # editing an existing crm scenario goes through forced_task_type and is not re-gated
    draft, _note = web_scenarios._draft_from_form(form, forced_task_type="crm", allowed_task_types=without)
    assert draft.task_type == "crm"


def test_deterministic_prompt_for_crm_with_empty_prompt():
    text = build_deterministic_prompt(name="CRM", description=None, task_type="crm", user_prompt="")
    assert text.startswith("Ты — аналитик CRM")


def test_ensure_gate_semantics():
    crm_gate.ensure_task_type_creatable("social", ("social",))
    crm_gate.ensure_task_type_creatable("crm", None)
    with pytest.raises(ValueError):
        crm_gate.ensure_task_type_creatable("CRM", ("social",))


def test_admin_form_never_offers_or_accepts_new_crm():
    from wtforms import ValidationError

    from app.admin.view_modules import scenarios as admin_scenarios

    assert "crm" not in [value for value, _label in admin_scenarios._admin_task_type_choices()]
    with pytest.raises(ValidationError):
        admin_scenarios._crm_only_if_existing(None, SimpleNamespace(data="crm", object_data="social"))
    admin_scenarios._crm_only_if_existing(None, SimpleNamespace(data="crm", object_data="crm"))
    admin_scenarios._crm_only_if_existing(None, SimpleNamespace(data="social", object_data=None))


def _no_connector(monkeypatch):
    async def fake():
        return crm_gate.creatable_task_types([])

    monkeypatch.setattr(crm_gate, "creatable_for_current_actor", fake)


def test_rest_create_rejects_crm_without_connector(monkeypatch):
    from fastapi import HTTPException

    from app.api.v1.endpoints import scenarios as rest
    from app.schemas.scenario import ScenarioCreate

    _no_connector(monkeypatch)
    with pytest.raises(HTTPException) as info:
        asyncio.run(rest.create_scenario(ScenarioCreate(name="x", task_type="crm"), _user=None))
    assert info.value.status_code == 422
    assert info.value.detail == crm_gate.CRM_CONNECTOR_REQUIRED


def test_rest_update_rejects_conversion_to_crm_but_allows_existing_crm(monkeypatch):
    from fastapi import HTTPException

    from app.api.v1.endpoints import scenarios as rest
    from app.schemas.scenario import ScenarioUpdate

    _no_connector(monkeypatch)
    state = {"task_type": "social"}

    async def fake_get(scenario_id):
        return SimpleNamespace(task_type=state["task_type"])

    class Stop(Exception):
        pass

    async def fake_update(scenario_id, **updates):
        raise Stop

    monkeypatch.setattr(rest.scenario_service, "get_scenario_by_id", fake_get)
    monkeypatch.setattr(rest.scenario_service, "update_scenario", fake_update)
    with pytest.raises(HTTPException) as info:
        asyncio.run(rest.update_scenario(1, ScenarioUpdate(task_type="crm"), _user=None))
    assert info.value.status_code == 422
    state["task_type"] = "crm"
    with pytest.raises(Stop):  # same-value edit passes the gate and reaches the service
        asyncio.run(rest.update_scenario(1, ScenarioUpdate(task_type="crm"), _user=None))


def test_agent_create_rejects_crm_without_connector(monkeypatch):
    from app.agent.toolset import scenarios as agent_scenarios

    async def fake():
        return crm_gate.creatable_task_types([])

    monkeypatch.setattr(agent_scenarios, "_creatable_for_actor", fake)
    fn = getattr(agent_scenarios.scenario_create, "__wrapped__", agent_scenarios.scenario_create)
    result = asyncio.run(fn(name="x", task_type="crm"))
    assert result == {"error": crm_gate.CRM_CONNECTOR_REQUIRED}


def test_connected_provider_ids_fail_closed_on_bad_identity():
    for tenant, actor in ((None, 1), (3, None), (True, 1), (3, True)):
        assert asyncio.run(crm_gate.connected_provider_ids(tenant, actor)) == []


def test_agent_clone_rejects_crm_without_connector(monkeypatch):
    from app.agent.toolset import scenarios as agent_scenarios
    from app.models import AgentScenario
    from app.services.ai.scenario_builder import ScenarioBuilder

    async def fake_gate():
        return crm_gate.creatable_task_types([])

    async def fake_get(**_kwargs):
        return SimpleNamespace(task_type="social")

    monkeypatch.setattr(agent_scenarios, "_creatable_for_actor", fake_gate)
    monkeypatch.setattr(AgentScenario.objects, "get", fake_get, raising=False)
    monkeypatch.setattr(
        ScenarioBuilder, "draft_from_scenario", staticmethod(lambda _s: SimpleNamespace(task_type="social"))
    )
    fn = getattr(agent_scenarios.scenario_clone, "__wrapped__", agent_scenarios.scenario_clone)
    result = asyncio.run(fn(source_id=1, new_name="copy", changes={"task_type": "crm"}))
    assert result == {"error": crm_gate.CRM_CONNECTOR_REQUIRED}
