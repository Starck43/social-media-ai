"""Typed parameter contract for task automation (P22-T22).

Covers the three things the card promises: an operation declares what it
consumes, an invalid value is refused with a bounded code before publication,
and a legacy payload reads through without losing a key.
"""

import pytest

from app.services.execution_plan_contracts import (
    OPERATIONS,
    Binding,
    ExecutionPlanError,
    map_social_plan,
    parse_execution_plan,
)
from app.services.task_parameters import (
    PARAMETER_MODELS,
    ParameterError,
    derive_from_legacy_payload,
    editor_error_field,
    editor_fields,
    parse_collection_parameters,
    parse_step_parameters,
    preserve_editor_draft,
    social_read_parameters,
)

__source_only__ = True

MAIL_PLAN = {
    "version": 1,
    "bindings": [
        {
            "name": "mail",
            "capability": "yandex_mail.headers.read",
            "resource_id": 12,
            "path": "INBOX",
            "workspace_account": "a" * 64,
        }
    ],
    "steps": [
        {
            "name": "read",
            "operation": "mail.read_headers",
            "bindings": ["mail"],
            "parameters": {"max_items": 200, "window": {"type": "rolling", "days": 7}},
        },
        {"name": "group", "operation": "mail.group_by_sender", "inputs": {"mail": ["read"]}},
    ],
}


def test_every_operation_declares_its_parameters():
    """A new operation without a parameter model is a contract gap, not a default."""
    assert set(PARAMETER_MODELS) == set(OPERATIONS)


def test_mail_plan_round_trips_with_typed_parameters():
    plan = parse_execution_plan(__import__("json").dumps(MAIL_PLAN))
    assert plan.steps[0].parameters == {"max_items": 200, "window": {"type": "rolling", "days": 7}}
    assert parse_execution_plan(plan.model_dump_json()) == plan


def test_flat_limits_stay_readable_for_older_revisions():
    """A revision written before parameters existed must keep loading."""
    legacy = {
        "version": 1,
        "bindings": MAIL_PLAN["bindings"],
        "steps": [
            {
                "name": "read",
                "operation": "mail.read_headers",
                "bindings": ["mail"],
                "max_items": 50,
                "window": {"type": "rolling", "days": 3},
            }
        ],
    }
    plan = parse_execution_plan(__import__("json").dumps(legacy))
    assert plan.steps[0].max_items == 50 and plan.steps[0].parameters is None


def test_both_parameter_forms_are_refused_as_ambiguous():
    ambiguous = {
        "version": 1,
        "bindings": MAIL_PLAN["bindings"],
        "steps": [
            {
                "name": "read",
                "operation": "mail.read_headers",
                "bindings": ["mail"],
                "max_items": 50,
                "parameters": {"max_items": 50},
            }
        ],
    }
    # The plan transport keeps its single stable code for every shape refusal;
    # the specific parameter code is exposed by `parse_step_parameters`, which
    # preview and publication call before they build a plan.
    with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
        parse_execution_plan(__import__("json").dumps(ambiguous))


def test_mail_read_without_any_limit_is_refused():
    unbounded = {
        "version": 1,
        "bindings": MAIL_PLAN["bindings"],
        "steps": [{"name": "read", "operation": "mail.read_headers", "bindings": ["mail"]}],
    }
    with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
        parse_execution_plan(__import__("json").dumps(unbounded))


def test_unknown_parameter_key_is_refused_not_ignored():
    unknown = {
        "version": 1,
        "bindings": MAIL_PLAN["bindings"],
        "steps": [
            {
                "name": "read",
                "operation": "mail.read_headers",
                "bindings": ["mail"],
                "parameters": {"max_items": 10, "folder": "INBOX"},
            }
        ],
    }
    with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
        parse_execution_plan(__import__("json").dumps(unknown))


@pytest.mark.parametrize(
    "raw",
    [
        {"max_items": 0},
        {"max_items": 5000},
        {"max_items": 10, "window": {"type": "rolling"}},
        {"max_items": "10"},
    ],
)
def test_invalid_mail_values_fail_closed(raw):
    with pytest.raises(ParameterError, match="invalid_step_parameters"):
        parse_step_parameters("mail.read_headers", raw)


def test_group_and_store_steps_accept_only_an_empty_block():
    assert parse_step_parameters("mail.group_by_sender", {}).model_dump() == {}
    with pytest.raises(ParameterError, match="invalid_step_parameters"):
        parse_step_parameters("messages.store_groups", {"destination": "messages"})


def test_analysis_targets_use_the_declared_vocabulary():
    assert parse_step_parameters("social.analyze", {"targets": {"brands": ["Север"]}})
    with pytest.raises(ParameterError, match="invalid_step_parameters"):
        parse_step_parameters("social.analyze", {"targets": {"difficulty_levels": ["high"]}})


def test_unknown_operation_has_no_parameter_model():
    with pytest.raises(ParameterError, match="invalid_operation"):
        parse_step_parameters("portal.list_objects", {})


def test_collection_block_is_normalised_and_unknown_keys_are_refused():
    block = parse_collection_parameters({"content_types": ["posts", "comments"], "limit": 40})
    assert block["content_types"] == ["posts", "comments"] and block["limit"] == 40
    with pytest.raises(ParameterError, match="unknown_collection_parameters"):
        parse_collection_parameters({"limit": 40, "min_likes": 5})


def test_saved_social_plan_validates_as_read_parameters():
    plan = {
        "source_scope": "selected",
        "source_ids": [101],
        "collection": {"content_types": ["posts"], "limit": 25},
        "window": {"type": "rolling", "days": 7},
        "goal": "собрать отзывы",
    }
    parsed = social_read_parameters(plan)
    assert parsed.collection.limit == 25 and parsed.window.days == 7


def test_social_plan_keeps_one_copy_of_the_intent():
    """The read step stores nothing; the social plan is the typed parameter set."""
    binding = Binding(name="vk", capability="vk.posts.read", resource_id=101, vk_access={"mode": "api"})
    plan = map_social_plan(
        {
            "task_plan": {
                "source_scope": "selected",
                "source_ids": [101],
                "vk_access": {"mode": "api"},
                "window": {"type": "rolling", "days": 7},
            }
        },
        job_type="collect",
        bindings=(binding,),
    )
    assert plan.steps[0].parameters is None
    assert plan.social_plan["collection"] == social_read_parameters(plan.social_plan).collection.model_dump(
        exclude_none=True
    )


def test_editor_fields_follow_the_graph_not_the_form():
    reminder = editor_fields(())
    mailbox = editor_fields(("mail.read_headers", "mail.group_by_sender"))
    social = editor_fields(("social.collect", "social.analyze"), ())
    assert reminder == ()
    assert "max_items" in mailbox and "scenario" not in mailbox
    assert "scenario" in social and "targets" in social and "max_items" not in social
    assert "location" not in social
    assert editor_fields(("social.collect", "social.analyze"), supports_location=True) == (
        "platform",
        "query",
        "match_mode",
        "window",
        "location",
        "scenario",
        "targets",
    )


def test_editor_draft_retains_mailbox_folder_pairs_across_steps():
    folders = [{"account": 7, "folder": "inbox"}, {"account": 9, "folder": "work"}]
    previous = {"mail_folders": folders, "query": "old"}
    assert preserve_editor_draft(previous, {}, ("mail.read_headers", "mail.group_by_sender")) == {
        "mail_folders": folders,
    }


def test_editor_draft_clears_location_on_platform_change():
    previous = {"platform": "vk", "location": "Kirov", "query": "art"}
    assert preserve_editor_draft(previous, {"platform": "telegram"}, ("social.collect",), supports_location=False) == {
        "platform": "telegram",
        "query": "art",
    }


def test_editor_draft_accepts_new_dependent_value_in_same_change():
    assert preserve_editor_draft(
        {"scenario": 7, "targets": ["old"]}, {"scenario": 9, "targets": ["new"]}, ("social.analyze",)
    ) == {"scenario": 9, "targets": ["new"]}


def test_editor_error_field_uses_bounded_validation_location():
    with pytest.raises(ParameterError, match="invalid_step_parameters") as invalid:
        parse_step_parameters("mail.read_headers", {"max_items": 10, "window": {"type": "rolling", "days": 0}})
    assert editor_error_field(invalid.value, ("mail.read_headers",)) == "window"
    assert editor_error_field(invalid.value, ("social.analyze",)) is None


def test_legacy_payload_reads_through_without_guessing():
    payload = {
        "task_plan": {
            "source_scope": "selected",
            "source_ids": [101],
            "collection": {"content_types": ["posts"], "limit": 30},
            "window": {"type": "fixed", "start": "2026-01-01", "end": "2026-01-31"},
            "scenario_id": 82,
            "digest": {"period": "week", "group_by": "themes", "time_breakdown": True},
        },
        "collection": {"limit": 30},
        "tracked_users": ["vk:1"],
        "keywords_list": ["доставка", "цены"],
        "keywords_match": "all",
        "brands": ["Север"],
        "mode": "job_history",
        "success_hours": 24,
        "something_new": 1,
    }
    derived = derive_from_legacy_payload(payload)
    assert derived.scenario_id == 82
    assert derived.collection.limit == 30 and derived.collection.content_types == ("posts",)
    assert derived.window.type == "fixed" and derived.window.start.isoformat() == "2026-01-01"
    assert derived.digest.period == "week" and derived.digest.time_breakdown is True
    assert derived.targets == {"brands": ["Север"]}
    assert derived.authors == ("vk:1",) and derived.phrases == ("доставка", "цены")
    assert derived.phrase_match == "all"
    # An unknown key is reported, never dropped silently.
    assert derived.unmapped == ("something_new",)


def test_legacy_payload_without_a_plan_stays_unbounded_and_valid():
    derived = derive_from_legacy_payload({"tracked_users": ["vk:7"]})
    assert derived.collection is None and derived.window is None and derived.digest is None
    assert derived.authors == ("vk:7",)


def test_malformed_legacy_collection_is_refused_not_repaired():
    with pytest.raises(ParameterError, match="invalid_step_parameters"):
        derive_from_legacy_payload({"collection": {"limit": 0}})


def test_empty_mail_group_parameters_reach_the_plan():
    plan = parse_execution_plan(__import__("json").dumps(MAIL_PLAN))
    assert plan.steps[1].parameters is None
    assert parse_step_parameters("mail.group_by_sender", None).model_dump() == {}
