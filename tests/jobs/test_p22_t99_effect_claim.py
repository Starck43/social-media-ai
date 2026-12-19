"""Bounded configuration, default fence and conservative non-billing identity."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.core.config import Settings, settings
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.task_run_effect_claim import DRILL_SCHEMA, effect_identity, guard_reason, synthetic_effect_sink
from app.services.task_run_worker import validate_runtime_plan

__source_only__ = True


def _plan(**changes):
    return {
        "steps": [{"name": "one", "operation": "social.cached", "bindings": ["cached"], "max_items": 5}],
        "bindings": [
            {"name": "cached", "capability": "vk.posts.read", "resource_id": 15, "vk_access": {"mode": "api"}}
        ],
        "effect_rehearsal": {"keywords": ["synthetic"], "rate_limit_per_hour": 1, "cooldown_seconds": 60},
        **changes,
    }


def test_rehearsal_requires_explicit_nonbillable_context_and_default_off(monkeypatch):
    plan = parse_execution_plan(json.dumps(_plan()))
    assert Settings.model_fields["NATIVE_EFFECT_REHEARSAL_ENABLED"].default is False
    monkeypatch.setattr(settings, "DB_SCHEMA", DRILL_SCHEMA)
    monkeypatch.setattr(settings, "NATIVE_EFFECT_REHEARSAL_ENABLED", True)
    with pytest.raises(ExecutionPlanError, match="unsupported_execution_effects"):
        validate_runtime_plan(plan)
    sink = AsyncMock()
    with synthetic_effect_sink(sink):
        validate_runtime_plan(plan)
        with monkeypatch.context() as wrong:
            wrong.setattr(settings, "DB_SCHEMA", "public")
            with pytest.raises(ExecutionPlanError, match="unsupported_execution_effects"):
                validate_runtime_plan(plan)
        monkeypatch.setattr(settings, "NATIVE_EFFECT_REHEARSAL_ENABLED", False)
        with pytest.raises(ExecutionPlanError, match="unsupported_execution_effects"):
            validate_runtime_plan(plan)
    sink.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"pay_with_own_account": True},
        {"legacy_effects": {"action_type": "COMMENT"}},
        {"effect_preview": {"keywords": ["same"]}, "dry_run": True},
        {"trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "Europe/Kirov"}},
        {
            "bindings": [
                {
                    "name": "cached",
                    "capability": "vk.posts.read",
                    "resource_id": 15,
                    "vk_access": {"mode": "user", "credential_id": 99},
                }
            ]
        },
    ],
)
def test_rehearsal_rejects_paid_legacy_scheduled_and_personal_effects(changes):
    with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
        parse_execution_plan(json.dumps(_plan(**changes)))


def test_cooldown_boundary_and_expired_uncertainty_are_not_replay_permission():
    config = parse_execution_plan(json.dumps(_plan())).effect_rehearsal
    now = datetime(2026, 12, 17, 9, tzinfo=timezone.utc)
    assert guard_reason(config, now, recent=1, latest_settled=None, held=False) == "effect_rehearsal_rate"
    assert guard_reason(config, now, recent=0, latest_settled=now - timedelta(seconds=60), held=False) is None
    assert (
        guard_reason(config, now, recent=0, latest_settled=now - timedelta(seconds=59), held=False)
        == "effect_rehearsal_cooldown"
    )
    assert (
        guard_reason(config, now, recent=0, latest_settled=now - timedelta(days=7), held=True)
        == "task_step_outcome_requires_review"
    )
    assert effect_identity("t99-fixture-effect-v1", 1, 2, "one", 3, 8) != effect_identity(
        "t99-fixture-effect-v1", 2, 2, "one", 3, 8
    )


@pytest.mark.parametrize(
    "condition",
    [
        {"kind": "USER_MENTION", "usernames": ["(a+)+"]},
        {"kind": "USER_MENTION", "usernames": ["@"]},
        {"kind": "ACTIVITY_SPIKE", "baseline_period_hours": 0, "spike_multiplier": 1},
        {"kind": "ACTIVITY_SPIKE", "baseline_period_hours": 24, "spike_multiplier": 1, "baseline": 0},
        {"kind": "SENTIMENT_THRESHOLD", "threshold": 2, "direction": "below"},
        {"kind": "SENTIMENT_THRESHOLD", "threshold": 0.2, "direction": "below", "scores": [0.1]},
    ],
)
def test_special_filter_rejects_patterns_and_plan_supplied_evidence(condition):
    with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
        parse_execution_plan(json.dumps(_plan(effect_rehearsal={"condition": condition})))
