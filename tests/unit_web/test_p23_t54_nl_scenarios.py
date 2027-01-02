"""Focused unit tests for P23-T54: NL 5-step scenario parser, 10 RU/CIS role templates, Skills, export, and HITL safety."""

from __future__ import annotations

import unittest

import importlib.util
from pathlib import Path

try:
    from app.services.ai.nl_scenario_builder import (
        ROLE_SCENARIO_TEMPLATES,
        WORKSPACE_SKILLS,
        build_canonical_scenario_payload,
        build_scenarios_dock_context,
        list_role_templates_with_status,
        parse_nl_scenario_draft,
    )
except ModuleNotFoundError:
    _mod_path = Path(__file__).resolve().parents[2] / "app/services/ai/nl_scenario_builder.py"
    _spec = importlib.util.spec_from_file_location("nl_scenario_builder", _mod_path)
    assert _spec and _spec.loader
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    ROLE_SCENARIO_TEMPLATES = _mod.ROLE_SCENARIO_TEMPLATES
    WORKSPACE_SKILLS = _mod.WORKSPACE_SKILLS
    build_canonical_scenario_payload = _mod.build_canonical_scenario_payload
    build_scenarios_dock_context = _mod.build_scenarios_dock_context
    list_role_templates_with_status = _mod.list_role_templates_with_status
    parse_nl_scenario_draft = _mod.parse_nl_scenario_draft


class P23T54NLScenarioBuilderTests(unittest.TestCase):
    def test_ten_ru_cis_role_templates_and_live_connector_statuses(self):
        self.assertEqual(len(ROLE_SCENARIO_TEMPLATES), 10)
        annotated = list_role_templates_with_status(connected_keys={"email", "telegram"})
        self.assertEqual(len(annotated), 10)
        proc = next(t for t in annotated if t["slug"] == "procurement_invoice_control")
        self.assertFalse(proc["all_connected"])
        self.assertEqual(proc["missing_count"], 1)  # 1C missing
        onec = next(s for s in proc["source_statuses"] if s["key"] == "onec")
        self.assertFalse(onec["connected"])
        self.assertTrue(onec["connect_href"].startswith("/sources"))

    def test_nl_prompt_parses_five_steps_without_side_effects(self):
        draft = parse_nl_scenario_draft(
            prompt="Каждое утро в 9:00 проверять почту и Telegram по счетам из 1С, готовить черновик претензии и выгружать Excel",
            connected_keys={"email"},
        )
        self.assertEqual(len(draft["steps"]), 5)
        self.assertEqual(draft["trigger"], "daily_0900")
        self.assertEqual(draft["task_type"], "documents")
        self.assertIn("email", draft["sources"])
        self.assertIn("telegram", draft["sources"])
        self.assertIn("onec", draft["sources"])
        self.assertEqual(draft["action"], "draft_reply")
        self.assertEqual(draft["export_format"], "xlsx")
        self.assertTrue(draft["require_hitl"])
        self.assertTrue(draft["hitl_locked"])
        self.assertGreaterEqual(len(draft["missing_sources"]), 2)

    def test_template_slug_expansion_populates_five_steps(self):
        draft = parse_nl_scenario_draft(template_slug="legal_contract_review", connected_keys={"yandex_disk", "local_disk", "email"})
        self.assertEqual(draft["template_slug"], "legal_contract_review")
        self.assertEqual(draft["export_format"], "docx")
        self.assertEqual(len(draft["missing_sources"]), 0)
        self.assertIn("contract_clause_citation", draft["skills"])
        with self.assertRaises(ValueError):
            parse_nl_scenario_draft(template_slug="nonexistent_slug")

    def test_canonical_mapping_forces_hitl_on_external_writes_even_when_unchecked(self):
        payload = build_canonical_scenario_payload(
            name="Контроль счетов",
            task_type="documents",
            trigger="daily_0900",
            sources=["email", "onec"],
            skills=["price_deviation_check", "structured_report_export"],
            instruction="Сверять счета и готовить черновик письма поставщику.",
            action="draft_reply",
            export_format="xlsx",
            require_hitl=False,  # caller attempts to turn off HITL on external write
        )
        self.assertTrue(payload["require_hitl"])
        self.assertFalse(payload["auto_external_write"])
        self.assertTrue(payload["scope"]["hitl_policy"]["require_confirmation"])
        self.assertFalse(payload["scope"]["hitl_policy"]["allow_auto_external_write"])
        self.assertEqual(payload["scope"]["report_export"], {"enabled": True, "format": "xlsx"})
        self.assertEqual(len(payload["scope"]["nl_builder"]["steps"]), 5)

    def test_canonical_validation_rejects_empty_sources_and_bad_enums(self):
        with self.assertRaises(ValueError):
            build_canonical_scenario_payload(name="", sources=["email"], instruction="test")
        with self.assertRaises(ValueError):
            build_canonical_scenario_payload(name="Valid", sources=[], instruction="test")
        with self.assertRaises(ValueError):
            build_canonical_scenario_payload(name="Valid", sources=["email"], instruction="test", export_format="exe")
        with self.assertRaises(ValueError):
            build_canonical_scenario_payload(name="Valid", sources=["email"], instruction="test", action="delete_db")

    def test_workspace_skills_and_dock_context(self):
        self.assertGreaterEqual(len(WORKSPACE_SKILLS), 5)
        dock = build_scenarios_dock_context(template_count=10, missing_connectors=2)
        self.assertEqual(dock["page_context"], "scenarios")
        self.assertGreaterEqual(len(dock["suggestions"]), 3)


if __name__ == "__main__":
    unittest.main()
