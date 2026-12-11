"""Transport contract and versioned legacy projection coverage."""

import json

import pytest

from app.services.execution_plan_contracts import (
    Binding,
    ExecutionPlanError,
    LegacyEffects,
    map_social_plan,
    parse_execution_plan,
)
from app.services.task_plans import TaskPlanError, parse_task_plan
from tests.shared.execution_plan_payloads import mail_plan

__source_only__ = True


@pytest.mark.parametrize("case", ["collect", "analyze", "digest"])
def test_saved_social_plan_round_trip(case):
    plan = {
        "platforms": ["vk"],
        "source_scope": "selected",
        "source_ids": [101],
        "vk_access": {"mode": "api"},
        "window": {"type": "rolling", "days": 7},
        "trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "Europe/Kirov"},
    }
    if case != "collect":
        plan["scenario_id"] = 82
    if case == "digest":
        plan.update(
            version=2,
            pipeline={"stages": ["collect", "analyze", "digest"]},
            digest={"window": {"type": "rolling", "days": 30}, "group_by": "themes", "time_breakdown": True},
        )
    binding = Binding(name="vk", capability="vk.posts.read", resource_id=101, vk_access={"mode": "api"})
    mapped = map_social_plan(
        {"task_plan": plan, "collect_before_analyze": case == "analyze"},
        job_type="collect" if case == "collect" else "analyze",
        bindings=(binding,),
        dry_run=True,
        effects=LegacyEffects(rate_limit_per_hour=2, cooldown_seconds=30),
    )
    restored = parse_execution_plan(mapped.model_dump_json())
    assert restored == mapped
    assert parse_task_plan(restored.social_plan) == parse_task_plan(plan)
    assert restored.dry_run and restored.legacy_effects.cooldown_seconds == 30
    assert restored.trigger.timezone == "Europe/Kirov"
    assert [step.operation for step in restored.steps] == {
        "collect": ["social.collect"],
        "analyze": ["social.collect", "social.analyze"],
        "digest": ["social.collect", "social.analyze", "social.digest"],
    }[case]


def test_legacy_empty_does_not_become_explicit_empty_or_unbounded():
    assert map_social_plan({"source_ids": []}, job_type="collect") is None
    with pytest.raises(TaskPlanError, match="task_plan_selected_sources_required"):
        map_social_plan({"task_plan": {"source_scope": "selected", "source_ids": []}}, job_type="collect")
    plan = map_social_plan({"task_plan": {"source_scope": "all", "vk_access": {"mode": "api"}}}, job_type="collect")
    assert not plan.bindings and plan.social_plan["source_scope"] == "all"


@pytest.mark.parametrize(
    "invalid", ["version", "unknown_port", "forward_link", "read_as_write", "scenario", "policy", "window"]
)
def test_invalid_execution_shape_rejected(invalid):
    plan = mail_plan(1, "a" * 64)
    parse_execution_plan(json.dumps(plan))
    if invalid == "version":
        plan["version"] = True
    elif invalid == "unknown_port":
        plan["steps"][1]["inputs"] = {"analysis": ["read"]}
    elif invalid == "forward_link":
        plan["steps"][1]["inputs"] = {"mail": ["save"]}
    elif invalid == "read_as_write":
        plan["steps"][2]["bindings"] = ["inbox"]
    elif invalid == "scenario":
        plan["steps"][1]["scenario_id"] = 1
    elif invalid == "window":
        plan["steps"][0]["window"] = {"type": "fixed", "start": "2026-01-02", "end": "2026-01-01"}
    else:
        plan["steps"][2]["on_failure"] = "continue_partial"
    with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
        parse_execution_plan(json.dumps(plan))


def _vk_collect_plan(*, discovery: bool, mode: str) -> dict:
    collection = {
        "candidates": {"confirm": "auto", "limit": 100},
        "comments": {"max_per_post": 100, "total": 2000},
        "content_types": ["posts"],
        "engagement_types": [],
        "limit": 1000,
        "queries": ["дизайнер интерьера"],
        "queries_match": "all",
        "version": 1,
    }
    if discovery:
        collection["discovery"] = {
            "city": {"id": 66, "name": "Kirov"},
            "communities": True,
            "people": True,
            "queries": ["дизайнер интерьера"],
            "queries_match": "all",
        }
    else:
        collection["discovery"] = {
            "people": False,
            "communities": False,
            "queries": [],
            "queries_match": "any",
        }
    pin_selection = {"mode": mode}
    return {
        "version": 1,
        "steps": [
            {
                "name": "collect",
                "operation": "social.collect",
                "inputs": {},
                "bindings": ["source_3190"],
                "parameters": {
                    "collection": collection,
                    "window": {"type": "since", "start": "2026-12-01"},
                },
            }
        ],
        "bindings": [
            {
                "name": "source_3190",
                "capability": "vk.posts.read",
                "resource_id": 3190,
                "credential_pin": {"selection": pin_selection, "kind": "vk_credential"},
            }
        ],
    }


def test_binding_required_methods_include_personal_search_for_discovery():
    from app.services.social.vk_task_access import USER_ONLY_METHODS, vk_mode_covers
    from app.services.task_execution_plans import _binding_vk_required_methods

    plan = parse_execution_plan(json.dumps(_vk_collect_plan(discovery=True, mode="api")))
    required = _binding_vk_required_methods(plan)["source_3190"]
    assert {"users.search", "groups.search"} <= required
    assert required & USER_ONLY_METHODS
    # The service credential cannot serve a discovery task; the personal one can.
    assert not vk_mode_covers("api", required)
    assert vk_mode_covers("user", required)


def test_intent_required_methods_come_from_lanes_not_source_type():
    from app.services.collection.intent import parse_collection_intent
    from app.services.social.vk_task_access import intent_required_methods, vk_mode_covers

    plain = parse_collection_intent({"collection": {"queries": ["дизайнер интерьера"]}})
    assert vk_mode_covers("api", intent_required_methods(plain))

    discovery = parse_collection_intent(
        {
            "collection": {
                "discovery": {
                    "people": True,
                    "communities": False,
                    "queries": ["дизайнер интерьера"],
                }
            }
        }
    )
    methods = intent_required_methods(discovery)
    assert "users.search" in methods and "groups.search" not in methods
    assert not vk_mode_covers("api", methods) and vk_mode_covers("user", methods)


def test_binding_required_methods_stay_service_capable_without_discovery():
    from app.services.social.vk_task_access import USER_ONLY_METHODS, vk_mode_covers
    from app.services.task_execution_plans import _binding_vk_required_methods

    plan = parse_execution_plan(json.dumps(_vk_collect_plan(discovery=False, mode="api")))
    required = _binding_vk_required_methods(plan)["source_3190"]
    assert not (required & USER_ONLY_METHODS)
    assert vk_mode_covers("api", required)
