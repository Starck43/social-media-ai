"""Source/offline proof of the bounded draft-only effect preview contract."""

import copy
import json

import pytest

from app.core.config import Settings, settings
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.task_run_worker import validate_runtime_plan

__source_only__ = True


def raw_plan():
    return {
        "dry_run": True,
        "bindings": [{"name": "cached", "capability": "vk.posts.read", "resource_id": 13}],
        "steps": [{"name": "review", "operation": "social.cached", "bindings": ["cached"], "max_items": 5}],
        "effect_preview": {
            "keywords": ["ремонт", "проект"],
            "mode": "all",
            "rate_limit_per_hour": 2,
            "cooldown_seconds": 60,
        },
    }


def test_preview_is_explicit_and_default_off(monkeypatch):
    plan = parse_execution_plan(json.dumps(raw_plan()))
    assert Settings.model_fields["NATIVE_EFFECT_PREVIEW_ENABLED"].default is False
    monkeypatch.setattr(settings, "NATIVE_EFFECT_PREVIEW_ENABLED", False)
    with pytest.raises(ExecutionPlanError, match="unsupported_execution_effects"):
        validate_runtime_plan(plan)
    monkeypatch.setattr(settings, "NATIVE_EFFECT_PREVIEW_ENABLED", True)
    validate_runtime_plan(plan)
    assert plan.effect_preview.keywords == ("ремонт", "проект")


@pytest.mark.parametrize(
    "overrides",
    [
        {"dry_run": False},
        {"pay_with_own_account": True},
        {"trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "Europe/Kirov"}},
        {"legacy_effects": {"action_type": "COMMENT"}},
        {"bindings": []},
    ],
)
def test_preview_has_no_paid_schedule_or_legacy_fallback(overrides):
    with pytest.raises(ExecutionPlanError):
        parse_execution_plan(json.dumps({**raw_plan(), **overrides}))


@pytest.mark.parametrize(
    "change",
    [
        {"operation": "social.collect"},
        {"max_items": 51},
        {"max_items": None},
        {"parameters": {}},
        {"on_failure": "continue_partial"},
    ],
)
def test_preview_cannot_invoke_collect_or_unbounded_or_alternate_reads(change):
    raw = raw_plan()
    raw["steps"][0].update(change)
    with pytest.raises(ExecutionPlanError):
        parse_execution_plan(json.dumps(raw))


@pytest.mark.parametrize("keywords", [[], [""], [" urgent "], ["same", "SAME"], ["row\nline"], ["x" * 81]])
def test_preview_keywords_are_bounded_nonempty_literals(keywords):
    raw = raw_plan()
    raw["effect_preview"]["keywords"] = keywords
    with pytest.raises(ExecutionPlanError):
        parse_execution_plan(json.dumps(raw))


def test_ordinary_plan_dump_and_legacy_refusal_unchanged(monkeypatch):
    raw = copy.deepcopy(raw_plan())
    raw.pop("effect_preview")
    monkeypatch.setattr(settings, "NATIVE_EFFECT_PREVIEW_ENABLED", True)
    plan = parse_execution_plan(json.dumps(raw))
    assert "effect_preview" not in plan.model_dump_json()
    validate_runtime_plan(plan)
    raw["legacy_effects"] = {"action_type": "COMMENT"}
    with pytest.raises(ExecutionPlanError, match="unsupported_execution_effects"):
        validate_runtime_plan(parse_execution_plan(json.dumps(raw)))
