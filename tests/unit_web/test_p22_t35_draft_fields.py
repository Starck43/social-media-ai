"""P22-T35: one draft field arrives as form text or as model JSON."""

from __future__ import annotations

import pytest
from starlette.datastructures import FormData

from app.services.task_editor_drafts import clean_fields


def test_numeric_scenario_id_is_the_same_form_value():
    assert clean_fields({"scenario_id": 10}) == {"scenario_id": "10"}
    assert clean_fields({"rolling_days": 14}) == {"rolling_days": "14"}
    assert clean_fields({"rolling_days": 14.0}) == {"rolling_days": "14"}


def test_boolean_and_list_scalars_are_coerced_to_control_values():
    assert clean_fields({"digest_period": "week"}) == {"digest_period": "week"}
    assert clean_fields({"search_everywhere": False}) == {"search_everywhere": "no"}
    assert clean_fields({"search_everywhere": True}) == {"search_everywhere": "yes"}
    assert clean_fields({"source_ids": [1, 2]}) == {"source_ids": ["1", "2"]}


def test_cleaned_draft_renders_its_controls_selected():
    """The stored value is what the editor form checks, not an English flag."""
    from app.web.deps import templates

    fields = clean_fields(
        {"digest_period": "week", "source_types": ["user", "group"], "search_everywhere": True, "scenario_id": 9}
    )
    html = templates.env.get_template("web/_task_editor_automation.html").render(
        values=fields,
        task_type="social",
        editing_task=True,
        compose_editor=False,
        automation={
            "platforms": {"vk": "VK"},
            "sources": [],
            "scenarios": [(9, "Отслеживание трендов")],
            "can_digest": True,
            "can_create_scenario": False,
            "connections": [],
        },
        selected_sources=[],
        timezone_name="Europe/Moscow",
        plan_preview=None,
        return_href="/web/tasks/1",
        embedded_editor=False,
    )
    assert 'name="digest_period"' in html
    assert 'value="week" selected' in html
    assert 'name="search_everywhere"' in html
    assert 'name="source_types" value="user"' in html
    assert 'name="source_types" value="group"' in html
    assert 'name="scenario_id" value="9"' in html
    assert 'data-popover-option="9" aria-selected="true"' in html


def test_browser_form_still_keeps_repeated_source_ids():
    form = FormData([("scenario_id", "10"), ("source_ids", "4"), ("source_ids", "7")])
    assert clean_fields(form) == {"scenario_id": "10", "source_ids": ["4", "7"]}


def test_unknown_fields_are_ignored_not_stored():
    assert clean_fields({"scenario_id": 10, "pay_with_own_account": "yes"}) == {"scenario_id": "10"}


def test_containers_and_non_scalars_fail_closed():
    for value in ({"nested": "x"}, [["x"]], object()):
        with pytest.raises(ValueError):
            clean_fields({"scenario_id": value})
    with pytest.raises(ValueError):
        clean_fields(["scenario_id", 10])


def test_null_optional_value_is_absent_not_an_error():
    assert clean_fields({"scenario_id": None, "rolling_days": 14}) == {"rolling_days": "14"}


def test_oversized_values_fail_closed():
    with pytest.raises(ValueError):
        clean_fields({"scenario_prompt": "x" * 24001})
    with pytest.raises(ValueError):
        clean_fields({"source_ids": [str(index) for index in range(101)]})
