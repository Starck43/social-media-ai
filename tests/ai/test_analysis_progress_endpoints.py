"""Shared progress diagnostics and coverage with synthetic jobs."""

from datetime import datetime, timezone
from types import SimpleNamespace

from app.web import task_presenters

SECRET = "PRIVATE-PROVIDER-DETAIL"


def _job(*, tenant_id=41):
    progress = {
        "attempt": 3,
        "total": 1,
        "completed": 0,
        "first": 0,
        "current": "Private source",
        "updated_at": "2026-10-17T09:00:00+00:00",
        "items": [
            {
                "source_id": 9,
                "name": "Private source",
                "state": "running",
                "raw_total": 12,
                "raw_processed": 3,
                "raw_selected": 4,
            }
        ],
    }
    return SimpleNamespace(
        id=88,
        tenant_id=tenant_id,
        job_type="analyze",
        status="failed",
        error=SECRET,
        attempts=3,
        locked_at=datetime(2026, 10, 16, tzinfo=timezone.utc),
        agent_task_id=None,
        payload={},
        result={
            "per_source": [
                {
                    "source_id": 9,
                    "name": "Previous attempt",
                    "raw_total": 99,
                    "raw_processed": 99,
                    "raw_selected": 99,
                }
            ],
            "progress": progress,
            "provider_payload": SECRET,
        },
    )


def test_pending_retry_diagnostics_do_not_reuse_prior_snapshot_counters_or_time():
    job = _job()
    job.status = "pending"

    diagnostics = task_presenters._diagnostics_view(job)

    assert diagnostics["selected"] is None
    assert diagnostics["remaining"] is None
    assert diagnostics["progress_updated_at"] is None


def test_cancelled_before_start_diagnostics_do_not_reuse_prior_snapshot():
    job = _job()
    job.error = "Cancelled before start"

    diagnostics = task_presenters._diagnostics_view(job)

    assert diagnostics["selected"] is None
    assert diagnostics["remaining"] is None
    assert diagnostics["progress_updated_at"] is None


def test_done_coverage_prefers_final_per_source_counters():
    job = _job()
    job.status = "done"
    job.result["per_source"] = [
        {
            "source_id": 9,
            "name": "Current",
            "raw_total": 8,
            "raw_processed": 8,
            "raw_selected": 8,
        }
    ]

    coverage = task_presenters._raw_coverage(job)

    assert coverage[0]["total"] == 8
    assert coverage[0]["processed"] == 8
    assert coverage[0]["percent"] == 100
