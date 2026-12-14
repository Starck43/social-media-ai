"""P22-T82: the former web delete endpoint no longer exists.

The real PostgreSQL race and missing-row assertions live in
tests/admin/test_p22_t82_job_controls.py. Here exercise the exact, side-effect-free
gate called inside the manager's row lock, not the removed router's doubles.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.jobs.operator_policy import allowed_now, operator_actions, operator_stamp
from app.jobs.recovery_policy import CANCELLED_BEFORE_START_ERROR, OPERATOR_CANCELLED_ERROR, OUTCOME_UNCONFIRMED_PREFIX


def row(**overrides):
    now = datetime.now(timezone.utc)
    values = dict(
        id=7,
        tenant_id=1,
        initiated_by_user_id=2,
        agent_task_id=None,
        task_run_id=None,
        job_type="learn",
        status="pending",
        attempts=0,
        run_at=now,
        started_at=None,
        finished_at=None,
        locked_at=None,
        updated_at=now,
        payload={},
        llm_cost=None,
        result=None,
        error=None,
    )
    return SimpleNamespace(**(values | overrides))


@pytest.mark.parametrize("status", ["pending", "done", "failed"])
def test_deletable_statuses_require_the_exact_confirmed_snapshot(status):
    job = row(status=status)
    stamp = operator_stamp(job)
    assert allowed_now(job, "delete", stamp)
    assert not allowed_now(None, "delete", stamp)
    assert not allowed_now(job, "delete", "")
    for changed in (
        {"id": 8},
        {"tenant_id": 4},
        {"initiated_by_user_id": 3},
        {"job_type": "reflect"},
        {"payload": {"source_ids": [7]}},
        {"status": "running"},
        {"status": "unknown"},
        {"started_at": job.run_at},
        {"attempts": 1},
        {"locked_at": job.run_at},
        {"result": {"changed": True}},
        {"updated_at": None},
        {"agent_task_id": 95},
        {"task_run_id": 88},
    ):
        current = SimpleNamespace(**(vars(job) | changed))
        assert not allowed_now(current, "delete", stamp), changed


@pytest.mark.parametrize(
    "changes",
    [
        {"initiated_by_user_id": None},
        {"initiated_by_user_id": True},
        {"initiated_by_user_id": 0},
        {"agent_task_id": 12},
        {"task_run_id": 73},
        {"payload": {"retry_of_job_id": 12}},
        {"llm_cost": 0.0},
        {"job_type": "prune"},
        {"job_type": "digest"},
        {"job_type": "unrecognised"},
        {"error": OUTCOME_UNCONFIRMED_PREFIX + "value_error"},
        {"error": OPERATOR_CANCELLED_ERROR},
        {"error": CANCELLED_BEFORE_START_ERROR},
        {"result": {"review_required": "yes"}},
        {"result": {"delivery_review": 1}},
        {"result": {"errors": 1}},
        {"result": {"status": "partial"}},
        {"result": {"diagnostic_code": "partial_delivery_requires_review"}},
        {"payload": []},
        {"result": "malformed"},
    ],
)
def test_delete_protects_task_system_billing_and_uncertain_evidence(changes):
    assert "delete" not in operator_actions(row(status="done", **changes))


def test_unclaimed_means_no_evidence_of_a_previous_attempt():
    for changes in (
        {"attempts": 1},
        {"started_at": datetime.now(timezone.utc)},
        {"locked_at": datetime.now(timezone.utc)},
        {"error": "retry"},
    ):
        assert not operator_actions(row(**changes))
