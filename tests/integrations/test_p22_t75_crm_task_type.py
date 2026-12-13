"""P22-T75 R1: `crm` task type enum, connector gate and migration shape (no DB)."""

import importlib.util
from pathlib import Path

from app.integrations.catalog.task_capabilities import creatable_task_types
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
