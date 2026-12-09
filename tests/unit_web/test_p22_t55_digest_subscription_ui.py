"""Subscription option and legacy history labels; no database required."""

__source_only__ = True

from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader

from app.services.execution_plan_contracts import OPERATIONS, Step
from app.services.task_editor_drafts import clean_fields

ROOT = Path(__file__).resolve().parents[2]


def test_subscription_draft_keeps_period_and_drops_retired_run_step_field():
    assert clean_fields({"digest_period": "week", "digest": "yes"}) == {"digest_period": "week"}


def test_legacy_digest_supports_partial_without_rewriting_old_failure_policy():
    assert OPERATIONS["social.digest"].partial
    step = Step(name="digest", operation="social.digest", inputs={"analysis": ["analyze"]}, scenario_id=1)
    assert step.on_failure == "stop"  # worker compatibility also covers persisted plans


def test_wizard_period_control_is_independent_of_scenario_and_explains_denial():
    env = Environment(loader=FileSystemLoader(str(ROOT / "app/web/templates")))
    env.filters["ui_label"] = str
    env.globals["csrf_token"] = lambda *args: "synthetic"
    env.globals["url_for"] = lambda *args, **kwargs: ""
    env.globals["static_v"] = lambda path: path
    template = env.get_template("web/_task_editor_automation.html")
    context = {
        "form_values": {"digest_period": "month"},
        "automation": {"platforms": {}, "source_types": {}, "sources": [], "scenarios": [], "can_digest": True},
        "timezone_name": "UTC",
        "request": SimpleNamespace(),
        "csrf": "synthetic",
    }
    output = template.render(**context)
    assert 'name="digest_period"' in output and 'value="month" selected' in output
    assert 'name="digest"' not in output and "Сценарий необязателен" in output
    context["automation"]["can_digest"] = False
    output = template.render(**context)
    assert 'name="digest_period" disabled' in output and "digestrun.create" in output
