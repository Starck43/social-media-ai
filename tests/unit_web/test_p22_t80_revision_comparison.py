"""Verify the bounded, deterministic comparison of authorized instruction snapshots."""

import pytest

from app.services.task_execution_plans import revision_comparison


def _definition(prompt, *, scenario_id=11, status="old"):
    return {
        "plan": {
            "steps": [{"scenario_id": scenario_id, "operation": "example", "parameters": {"secret": status}}],
            "bindings": [{"selection": {"resource_id": status}}],
        },
        "methodology": {
            "scenarios": {
                str(scenario_id): {
                    "base_prompt": prompt,
                    "scope": {"connection": status},
                    "summary_prompt": f"NOT_FOR_DISPLAY:{status}",
                }
            }
        },
        "revision_meta": {"diff_tags": ["ignore copied rollback tags"]},
    }


def test_comparison_uses_adjacent_content_and_projects_only_instruction_text():
    previous = _definition("Old line")
    current = _definition("<script>new line</script>", status="new")
    comparison = revision_comparison(3, previous, current)
    assert comparison == {
        "previous": 3,
        "tags": ["промпт", "направления", "источники", "параметры сбора"],
        "changes": [{"label": "Текст инструкции", "before": "Old line", "after": "<script>new line</script>"}],
    }
    # The service returns plain text. The consumer must render it through Jinja autoescape.
    assert "NOT_FOR_DISPLAY" not in repr(comparison)
    assert "secret" not in repr(comparison)


def test_comparison_bounds_text_but_keeps_late_change_visible():
    prefix = "A" * 2800
    before = _definition(prefix + " OLD " + "B" * 2800)
    after = _definition(prefix + " NEW " + "B" * 2800)
    change = revision_comparison(7, before, after)["changes"][0]
    assert len(change["before"]) <= 1800 and len(change["after"]) <= 1800
    assert " OLD " in change["before"] and " NEW " in change["after"]


@pytest.mark.parametrize("old,new", [(None, {}), ({}, None), ([], {}), ({}, {"plan": {"steps": 5}})])
def test_comparison_unavailable_for_unreadable_or_first_revision(old, new):
    assert revision_comparison(3, old, new) is None


def test_comparison_marks_replaced_scenario_and_handles_unchanged_text():
    before = _definition("Same")
    after = _definition("Same", scenario_id=12)
    assert revision_comparison(4, before, after) == {"previous": 4, "tags": ["сценарий"], "changes": []}
