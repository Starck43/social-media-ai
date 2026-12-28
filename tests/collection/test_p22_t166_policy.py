"""Search bindings and versioned policy read contracts."""

import json

import pytest

from app.services.execution_plan_contracts import ExecutionPlan
from app.services.task_search_recovery import is_social_search
from app.services.tenancy.service_plan_policy import SEARCH_COUNTERS, ServicePlanPolicyError, search_policy

__source_only__ = True


def test_phrase_kept_on_source_still_uses_the_batch():
    plan = ExecutionPlan.model_validate_json(
        json.dumps(
            {
                "bindings": [
                    {"name": "phrase", "resource_id": 1, "capability": "vk.posts.search", "vk_access": {"mode": "api"}}
                ],
                "steps": [{"name": "collect", "operation": "social.collect", "bindings": ["phrase"], "max_items": 2}],
            }
        )
    )
    assert is_social_search(plan)


@pytest.mark.parametrize("value", [-1, None, True, 2.4, "100", 2**64])
def test_limits_are_exact_and_fail_closed(value):
    definition = dict(
        automatic=False, batch=dict.fromkeys(SEARCH_COUNTERS, 10), daily=dict.fromkeys(SEARCH_COUNTERS, 20)
    )
    frozen = search_policy(definition)
    definition["daily"]["comments"] = value
    assert frozen.daily["comments"] == 20
    with pytest.raises(ServicePlanPolicyError, match="invalid_search_policy"):
        search_policy(definition)
