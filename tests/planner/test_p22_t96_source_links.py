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


@pytest.mark.parametrize("ids", [[8, 3], [8, 8], [8], [8, 5], [8, 3, 5], [8, None]])
def test_complete_receipt_requires_exact_source_multiset(ids):
    sources = [{"source_id": key, "staged_items": 0} for key in ids]
    result = {"coverage": "complete", "steps": {"read_posts": {"status": "done", "sources": sources}}}
    assert _complete_read(result, [3, 8]) is (ids == [8, 3])
    assert not _complete_read({**result, "coverage": "partial"}, [3, 8])
