"""Compare stored social effects to an admitted legacy snapshot, without dispatch."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.ai.trigger_evaluator import TriggerEvaluator
from app.services.execution_plan_contracts import (
    Binding,
    ExecutionPlanError,
    LegacyEffects,
    map_social_plan,
    parse_execution_plan,
)
from app.services.social.guards import GuardsChecker
from app.services.task_pipeline import _task_view
from app.services.task_run_worker import validate_runtime_plan
from app.types import AgentActionType, BotTriggerType

__source_only__ = True


def _round_trip(**settings):
    owner = SimpleNamespace(id=73, tenant_id=13, cron_expr="0 9 * * *", launch_job_id=None, sources=[])
    snapshot = {"action_type": "COMMENT", **settings}
    payload = {
        "task_plan": {
            "platforms": ["vk"],
            "source_scope": "selected",
            "source_ids": [101],
            "vk_access": {"mode": "api"},
            "window": {"type": "rolling", "days": 7},
            "trigger": {"type": "schedule", "cron": owner.cron_expr, "timezone": "Europe/Kirov"},
            "scenario_id": 82,
        }
    }
    binding = Binding(name="vk", capability="vk.posts.read", resource_id=101, vk_access={"mode": "api"})
    mapped = map_social_plan(
        payload, job_type="analyze", bindings=(binding,), dry_run=True, effects=LegacyEffects(**snapshot)
    )
    plan = parse_execution_plan(mapped.model_dump_json())
    with pytest.raises(ExecutionPlanError, match="unsupported_execution_effects"):
        validate_runtime_plan(plan)
    before = _task_view(owner, payload, {**snapshot, "dry_run": True})
    after = _task_view(owner, payload, {**plan.legacy_effects.model_dump(), "dry_run": plan.dry_run})
    assert before == after and after.dry_run and after.action_type == AgentActionType.COMMENT
    return before, after


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,config,expected",
    [
        ("KEYWORD_MATCH", {"keywords": ["urgent", "help"], "mode": "all"}, [1]),
        ("USER_MENTION", {"usernames": ["@team"]}, [2]),
        ("ACTIVITY_SPIKE", {"baseline_period_hours": 12, "spike_multiplier": 2}, [1, 2]),
        ("ACTIVITY_SPIKE", {"baseline_period_hours": 12, "spike_multiplier": 3}, []),
        ("SENTIMENT_THRESHOLD", {"threshold": 0.3, "direction": "below"}, [2]),
    ],
)
async def test_effect_projection_preserves_filter_decisions(kind, config, expected):
    evaluator = TriggerEvaluator()
    evaluator._get_baseline_content_count = AsyncMock(return_value=1)
    items = [
        {"id": 1, "text": "Urgent help", "result": {"sentiment": {"score": 0.3}}},
        {"id": 2, "text": "Help @team", "result": {"sentiment": {"score": 0.2}}},
    ]
    for view in _round_trip(trigger_type=kind, trigger_config=config):
        assert view.trigger_type == BotTriggerType[kind]
        candidates = await evaluator.should_analyze(items, view)
        assert [item["id"] for item in candidates if await evaluator.should_act(item["result"], view)] == expected
    if kind == "ACTIVITY_SPIKE":
        assert evaluator._get_baseline_content_count.await_count == 2
        evaluator._get_baseline_content_count.assert_awaited_with(hours=12)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limit,count,age,allowed", [(0, 0, 120, False), (2, 2, 120, False), (2, 1, 5, False), (2, 1, 120, True)]
)
async def test_effect_projection_keeps_the_original_action_budget(limit, count, age, allowed):
    for view in _round_trip(rate_limit_per_hour=limit, cooldown_seconds=60):
        ledger = AsyncMock()
        ledger.count_actions_in_window.return_value = count
        ledger.get_last_action_time.return_value = datetime.now(timezone.utc) - timedelta(seconds=age)
        assert (await GuardsChecker(ledger).check(view))[0] is allowed
        ledger.count_actions_in_window.assert_awaited_once_with(agent_task_id=73, hours=1)
        if count < limit:
            ledger.get_last_action_time.assert_awaited_once_with(agent_task_id=73)
        else:
            ledger.get_last_action_time.assert_not_awaited()
