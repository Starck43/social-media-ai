"""P22-T82: immutable operator replay and cancel gates; no old dispatcher shortcut."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.jobs.attempt_budget import ATTEMPT_BUDGET_STOP_PREFIX
from app.jobs.operator_policy import allowed_now, operator_actions, operator_stamp
from app.jobs.recovery_policy import OPERATOR_CANCELLED_ERROR, OUTCOME_UNCONFIRMED_PREFIX


def receipt(**overrides):
    now = datetime.now(timezone.utc)
    values = dict(
        id=7,
        tenant_id=31,
        initiated_by_user_id=4,
        agent_task_id=None,
        task_run_id=None,
        job_type="learn",
        status="failed",
        attempts=1,
        run_at=now,
        started_at=now,
        finished_at=None,
        locked_at=now,
        updated_at=now,
        payload={},
        llm_cost=None,
        result={},
        error=None,
    )
    return SimpleNamespace(**(values | overrides))


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "running"},
        {"status": "pending"},
        {"job_type": "prune"},
        {"job_type": "collect"},
        {"job_type": "analyze"},
        {"job_type": "digest"},
        {"task_run_id": 17},
        {"agent_task_id": 2},
        {"initiated_by_user_id": None},
        {"error": ATTEMPT_BUDGET_STOP_PREFIX + "old"},
        {"error": OUTCOME_UNCONFIRMED_PREFIX + "unknown"},
        {"error": OPERATOR_CANCELLED_ERROR},
        {"result": {"operator_review": True}},
        {"result": {"status": "digest_run_in_progress_requires_review"}},
    ],
)
def test_replay_never_bypasses_admission_or_uncertainty(changes):
    assert "replay" not in operator_actions(receipt(**changes))


@pytest.mark.parametrize("status", ["done", "failed"])
def test_replay_requires_same_parent_state_and_detached_source_rules(status):
    parent = receipt(status=status)
    stamp = operator_stamp(parent)
    assert allowed_now(parent, "replay", stamp)
    parent.payload = {"foreign": "changed"}
    assert not allowed_now(parent, "replay", stamp)
    parent.job_type = "analyze"
    assert not allowed_now(parent, "replay", operator_stamp(parent))


def test_cancel_accepts_heartbeat_but_never_a_new_claim_or_protected_row():
    active = receipt(status="running")
    stamp = operator_stamp(active)
    active.locked_at += timedelta(seconds=30)
    active.updated_at = active.locked_at
    active.result = {"progress": {"attempt": 1}}
    assert operator_actions(active) == ("cancel",)
    assert allowed_now(active, "cancel", stamp)
    for changes in (
        {"attempts": 2},
        {"started_at": active.locked_at},
        {"task_run_id": 1},
        {"agent_task_id": 2},
        {"initiated_by_user_id": None},
        {"status": "failed"},
        {"tenant_id": 33},
        {"attempts": 0},
        {"result": {"needs_review": True}},
        {"started_at": None},
    ):
        row = SimpleNamespace(**(vars(active) | changes))
        assert not allowed_now(row, "cancel", stamp), changes
