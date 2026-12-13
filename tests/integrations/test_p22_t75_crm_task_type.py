"""P22-T75 R1: `crm` task type enum, connector gate and migration shape (no DB)."""

import importlib.util
from pathlib import Path

from app.integrations.catalog.crm_gate import creatable_task_types
from app.types.enums.analysis_types import ScenarioTaskType

_MIGRATION = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "p22t75_crm_task_type.py"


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


def test_agent_create_and_clone_use_the_gate():
    import inspect

    from app.agent.toolset import scenarios as agent_scenarios

    for fn in (agent_scenarios.scenario_create, agent_scenarios.scenario_clone):
        src = inspect.getsource(getattr(fn, "__wrapped__", fn))
        assert "ensure_task_type_creatable(draft.task_type, await _creatable_for_actor())" in src
