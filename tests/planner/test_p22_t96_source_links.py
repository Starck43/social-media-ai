"""Unprivileged shape checks for the disposable selected-source rehearsal."""

from types import SimpleNamespace

import pytest

from app.services.planner.legacy_migration import LegacyMappingConflict
from app.services.task_creation import prepare_task_plan_create
from scripts.rehearse_collect_handoff import _complete_read, _plan


def _schedule(ids):
    cron = "0 9 * * *"
    plan = prepare_task_plan_create(
        {},
        {
            "source_scope": "selected",
            "source_ids": ids,
            "vk_access": {"mode": "api"},
            "trigger": {"type": "schedule", "cron": cron, "timezone": "Europe/Kirov"},
        },
        job_type="collect",
    )
    return SimpleNamespace(
        job_type="collect",
        cron_expr=cron,
        payload=plan.payload,
        dry_run=False,
        trigger_config=None,
        trigger_type=None,
        action_type=None,
        agent_scenario_id=None,
        cooldown_seconds=None,
        rate_limit_per_hour=None,
        launch_key=None,
        launch_fingerprint=None,
        launch_job_id=None,
        last_run_at=None,
        last_status=None,
        last_error=None,
    )


def test_ordered_pair_uses_the_saved_selection_not_the_sorted_join_order():
    plan = _plan(_schedule([8, 3]), [3, 8])
    assert [b.resource_id for b in plan.bindings] == [8, 3]
    assert plan.steps[0].bindings == ("src_1", "src_2")
    assert all(b.capability == "vk.posts.read" and b.selection().vk_access.mode == "api" for b in plan.bindings)


def test_one_link_keeps_the_existing_published_shape():
    plan = _plan(_schedule([3]), [3])
    assert plan.steps[0].bindings == ("vk",)
    assert plan.bindings[0].resource_id == 3


@pytest.mark.parametrize("links", [[], [3], [3, 5], [3, 3, 8], [3, 8, 9]])
def test_never_trim_or_widen_drifted_links(links):
    with pytest.raises(LegacyMappingConflict, match="unsupported_collection"):
        _plan(_schedule([8, 3]), links)


def test_larger_cohorts_remain_on_hold():
    with pytest.raises(LegacyMappingConflict, match="unsupported_collection"):
        _plan(_schedule([3, 8, 9]), [3, 8, 9])


def _coverage(*ids):
    return [
        part
        for key in ids
        for part in ({"source_id": key, "staged_items": 0}, {"source_id": key, "status": "done", "count": 0})
    ]


def _receipt(sources, *, count=0):
    return {"coverage": "complete", "steps": {"read_posts": {"status": "done", "count": count, "sources": sources}}}


@pytest.mark.parametrize("ids", [[8, 3], [8, 8], [8], [8, 5], [8, 3, 5], [8, None]])
def test_complete_receipt_requires_exact_source_multiset(ids):
    result = _receipt(_coverage(*ids))
    assert _complete_read(result, [3, 8]) is (ids == [8, 3])
    assert not _complete_read({**result, "coverage": "partial"}, [3, 8])


def test_single_source_needs_both_staging_and_completion():
    staged, done = _coverage(3)
    assert _complete_read(_receipt([staged, done]), [3])
    assert not _complete_read(_receipt([staged]), [3])
    assert not _complete_read(_receipt([done]), [3])


def test_correct_total_number_of_parts_does_not_prove_matching_sources():
    a, b, c, d = _coverage(8, 3)
    for parts in ([a, b, c, c], [a, b, d, d], [a, a, d, d], [a, b, c, {**d, "source_id": 5}], [a, b, c, d, b]):
        assert not _complete_read(_receipt(parts), [3, 8])


@pytest.mark.parametrize(
    "change",
    [
        {"status": "unavailable"},
        {"count": False},
        {"count": 0.0},
        {"count": -1},
        {"count": 1},
        {"staged_items": 0},
        {"source_id": True},
        {"lane": "vk_comments"},
    ],
)
def test_malformed_or_contradictory_completion_stops_reversal(change):
    staged, done = _coverage(1)
    assert not _complete_read(_receipt([staged, {**done, **change}]), [1])


@pytest.mark.parametrize("value", [None, True, 0.0, -1])
def test_unknown_staging_count_stops_reversal(value):
    staged, done = _coverage(8)
    assert not _complete_read(_receipt([{**staged, "staged_items": value}, done]), [8])


def test_collected_references_match_returned_items_not_new_staging_count():
    # Already staged items can still be selected for this run.
    sources = _coverage(8, 3)
    sources[1]["count"] = 2
    result = _receipt(sources, count=2)
    assert not _complete_read(result, [3, 8])
    first = {"kind": "collected", "id": 21, "source_ids": [8]}
    second = {**first, "id": 22}
    result["artifacts"] = {"read_posts": [first, second]}
    assert _complete_read(result, [3, 8])
    for change in (
        {"kind": "analysis"},
        {"source_ids": [3]},
        {"source_ids": [5]},
        {"source_ids": [8, 3]},
        {"id": 21},
        {"id": True},
    ):
        result["artifacts"] = {"read_posts": [first, {**second, **change}]}
        assert not _complete_read(result, [3, 8])


def test_complete_envelope_does_not_hide_unrelated_or_uncertain_work():
    result = _receipt(_coverage(3))
    assert not _complete_read({**result, "code": "task_outcome_unknown"}, [3])
    assert not _complete_read({**result, "artifacts": {"analyze": []}}, [3])
    result["steps"]["other"] = {"status": "done"}
    assert not _complete_read(result, [3])
