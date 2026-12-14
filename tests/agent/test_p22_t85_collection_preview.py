"""Verify the actual compact prompt example and explicit activation boundaries."""

import json
import re

import pytest

from app.agent.prompts import TASK_SECTION
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan, parse_preview_plan
from app.services.task_parameters import plan_requires_paid_model

__source_only__ = True


def _example():
    return json.loads(re.search(r'`(\{"social_plan":.*?\})`', TASK_SECTION).group(1))


def test_prompt_builds_a_pinned_collection_and_analysis_requires_an_explicit_scenario():
    draft = _example()
    plan, expanded = parse_preview_plan(json.dumps(draft))
    assert expanded and not plan_requires_paid_model(plan)
    assert plan.trigger.type == "schedule" and [step.operation for step in plan.steps] == ["social.collect"]
    assert parse_execution_plan(plan.model_dump_json()) == plan
    with pytest.raises(ExecutionPlanError):
        parse_execution_plan(json.dumps(draft))
    draft["social_plan"].update(scenario_id=19, source_ids=[12, 14], vk_access={"mode": "user", "credential_id": 7})
    analysis, expanded = parse_preview_plan(json.dumps(draft))
    assert expanded and plan_requires_paid_model(analysis) and not analysis.pay_with_own_account
    assert [step.operation for step in analysis.steps] == ["social.collect", "social.analyze"]
    assert analysis.steps[-1].scenario_id == 19
    assert [binding.resource_id for binding in analysis.bindings] == [12, 14]
    assert all(binding.selection().vk_access.credential_id == 7 for binding in analysis.bindings)


@pytest.mark.parametrize(
    "changes",
    [
        {"source_ids": [42, 42]},
        {"source_ids": []},
        {"vk_access": None},
        {"window": None},
        {"trigger": None},
        {"trigger": {"type": "schedule", "cron": "0 9 * * *"}},
        {"platforms": ["telegram"]},
        {"collection": {"ignorable": True}},
        {"source_scope": "all", "source_ids": []},
        {"pay_with_own_account": True},
    ],
)
def test_incomplete_or_lossy_draft_is_refused(changes):
    draft = _example()
    draft["social_plan"].update(changes)
    with pytest.raises(ExecutionPlanError):
        parse_preview_plan(json.dumps(draft))


def test_confirmations_distinguish_publication_activation_and_immediate_run():
    from app.agent.runtime import _human_confirmation

    args = {"task_id": 72, "revision": 4}
    assert "включить расписание задачи №72" in _human_confirmation("work_task_schedule", dict(args, enabled=True))
    assert "отключить расписание задачи №72" in _human_confirmation("work_task_schedule", dict(args, enabled=False))
    assert "запустить задачу №72 сейчас" in _human_confirmation("work_task_run", args)
    assert "оплатой" not in _human_confirmation("work_task_publish", args)
    assert "оплатой" in _human_confirmation("work_task_publish", dict(args, plan={"pay_with_own_account": True}))
