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
    step = Step(name="digest", operation="social.digest", inputs={"analysis": ("analyze",)}, scenario_id=1)
    assert step.on_failure == "stop"  # worker compatibility also covers persisted plans


def test_wizard_period_control_is_independent_of_scenario_and_explains_denial():
    env = Environment(loader=FileSystemLoader(str(ROOT / "app/web/templates")))
    env.filters["ui_label"] = str
    env.globals["csrf_token"] = lambda *args: "synthetic"
    env.globals["url_for"] = lambda *args, **kwargs: ""
    env.globals["static_v"] = lambda path: path
    template = env.get_template("web/_task_editor_automation.html")
    context = {
        "values": {"digest_period": "month"},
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


def test_delivery_history_labels_legacy_built_rows_as_unsent_task_summaries():
    from datetime import date

    from jinja2 import ChoiceLoader, DictLoader

    env = Environment(
        loader=ChoiceLoader(
            [
                DictLoader({"web/base.html": "{% block content %}{% endblock %}"}),
                FileSystemLoader(str(ROOT / "app/web/templates")),
            ]
        )
    )
    env.filters["human_dt"] = lambda value, **kwargs: str(value)
    env.filters["ui_label"] = str
    row = SimpleNamespace(
        id=1,
        period="custom",
        period_start=date.today(),
        period_end=date.today(),
        status="built",
        channel="web",
        agent_task_id=None,
        chat_id=None,
        llm_cost=None,
        created_at=date.today(),
        content="Stored summary",
        error=None,
    )
    output = env.get_template("web/digests.html").render(
        runs=[row],
        stats={"sent": 0, "failed": 0, "skipped": 0, "cost_usd": 0},
        delivery=None,
        preview_text=None,
        periods=[],
        perms=None,
    )
    assert "Сводка задачи · без отправки" in output and "Stored summary" in output
