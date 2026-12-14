"""Standalone regression tests for SQLAdmin queue-health signals.

Owner: python tests/test_jobs_queue_signals.py
No application/DB/provider imports or route-server startup: `app/jobs/queue_diagnostics.py` is
loaded with module-local import doubles. The real recovery-policy vocabulary is
used, so "unconfirmed" means exactly what the job list already shows.
"""

import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from source_import_isolation import load_isolated_source

ROOT = Path(__file__).resolve().parents[2]
BUDGET = load_isolated_source("app.jobs._signals_budget", ROOT / "app/jobs/attempt_budget.py")
POLICY = load_isolated_source(
    "app.jobs._signals_policy", ROOT / "app/jobs/recovery_policy.py", {"app.jobs.attempt_budget": BUDGET}
)
ATTEMPT_BUDGET_STOP_PREFIX = BUDGET.ATTEMPT_BUDGET_STOP_PREFIX
OUTCOME_UNCONFIRMED_PREFIX = POLICY.OUTCOME_UNCONFIRMED_PREFIX
OPERATOR_CANCELLED_ERROR = POLICY.OPERATOR_CANCELLED_ERROR
NOW = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
SECRET = "token=sk-live-secret payload chat_id=123"


def job(status, *, run_at=None, locked_at=None, error=None):
    return SimpleNamespace(status=status, run_at=run_at, locked_at=locked_at, error=error)


def minutes_ago(minutes):
    return NOW - timedelta(minutes=minutes)


class QueueSignalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.source = load_isolated_source(
            "app.jobs._queue_signals_isolated",
            ROOT / "app/jobs/queue_diagnostics.py",
            {"app.jobs.recovery_policy": POLICY},
        )

    def signals(self, rows):
        return self.source.queue_signals(rows, NOW)

    def test_empty_queue_has_no_signal(self):
        self.assertEqual(
            self.signals([]),
            {
                "overdue_pending": 0,
                "oldest_overdue_minutes": None,
                "stale_running": 0,
                "unconfirmed_failed": 0,
                "quarantined": 0,
            },
        )

    def test_overdue_pending_counts_only_due_rows_past_threshold(self):
        threshold = self.source.OVERDUE_PENDING_MINUTES
        rows = [
            job("pending", run_at=minutes_ago(threshold)),  # exactly at the threshold
            job("pending", run_at=minutes_ago(threshold + 47)),
            job("pending", run_at=minutes_ago(threshold - 1)),  # due, but recent
            job("pending", run_at=NOW + timedelta(minutes=30)),  # retry backoff / future schedule
            job("pending", run_at=None),
        ]
        result = self.signals(rows)
        self.assertEqual(result["overdue_pending"], 2)
        self.assertEqual(result["oldest_overdue_minutes"], threshold + 47)

    def test_stale_running_uses_reaper_cutoff(self):
        cutoff = self.source.STALE_RUNNING_MINUTES
        self.assertEqual(cutoff, 30)  # JobManager.reap_stale default
        rows = [
            job("running", locked_at=minutes_ago(cutoff + 1)),
            job("running", locked_at=minutes_ago(cutoff)),  # not older than the cutoff
            job("running", locked_at=minutes_ago(1)),  # heartbeat is renewing it
            job("running", locked_at=None),
        ]
        self.assertEqual(self.signals(rows)["stale_running"], 1)

    def test_naive_timestamps_are_treated_as_utc(self):
        naive = (NOW - timedelta(minutes=120)).replace(tzinfo=None)
        result = self.signals([job("pending", run_at=naive), job("running", locked_at=naive)])
        self.assertEqual((result["overdue_pending"], result["oldest_overdue_minutes"]), (1, 120))
        self.assertEqual(result["stale_running"], 1)

    def test_unconfirmed_failures_use_recovery_vocabulary(self):
        rows = [
            job("failed", error=OUTCOME_UNCONFIRMED_PREFIX + "lease lost"),
            job("failed", error=ATTEMPT_BUDGET_STOP_PREFIX + "budget"),
            job("failed", error="known_delivery_failure"),
            job("failed", error=None),
            job("done", error=OUTCOME_UNCONFIRMED_PREFIX),
        ]
        self.assertEqual(self.signals(rows)["unconfirmed_failed"], 2)

    def test_quarantined_counts_only_the_unconfirmed_outcome_prefix(self):
        rows = [
            job("failed", error=OUTCOME_UNCONFIRMED_PREFIX + "lease lost"),
            job("failed", error=OUTCOME_UNCONFIRMED_PREFIX),
            job("failed", error=ATTEMPT_BUDGET_STOP_PREFIX + "budget"),
            job("failed", error=OPERATOR_CANCELLED_ERROR),
            job("failed", error="known_delivery_failure"),
            job("failed", error=None),
            job("done", error=OUTCOME_UNCONFIRMED_PREFIX),
            job("running", error=OUTCOME_UNCONFIRMED_PREFIX),
        ]
        result = self.signals(rows)
        # Operational stops stay review-only in the generic count, never quarantine.
        self.assertEqual(result["quarantined"], 2)
        self.assertEqual(result["unconfirmed_failed"], 4)

    def test_signals_are_counts_only_and_never_echo_row_content(self):
        rows = [
            job("pending", run_at=minutes_ago(90), error=SECRET),
            job("running", locked_at=minutes_ago(90), error=SECRET),
            job("failed", error=OUTCOME_UNCONFIRMED_PREFIX + SECRET),
        ]
        result = self.signals(rows)
        for value in result.values():
            self.assertTrue(value is None or type(value) is int)
        self.assertNotIn("secret", repr(result))

    # Workspace-scoped overview, active/history filtering, and redaction are
    # asserted via SQLAdmin/PG (test_p22_t82_job_controls) and JobManager
    # (test_jobs_lifecycle_replay_db), not a route-local list double.
    def test_page_renders_signals_without_row_content(self):
        page = (ROOT / "app/templates/sqladmin/job_list.html").read_text()
        for name in (
            "overdue_pending",
            "oldest_overdue_minutes",
            "stale_running",
            "unconfirmed_failed",
            "quarantined",
        ):
            self.assertIn(f"signals.{name}", page)
        start = page.index("{% if signals.overdue_pending or signals.stale_running")
        banner = page[start : page.index("</div>\n  {% endif %}", start)]
        # Quarantine is an inline subset of the unconfirmed-outcome warning, so
        # the banner still renders when only quarantined rows exist.
        self.assertIn("signals.quarantined", page[start : page.index("%}", start) + 2])
        self.assertIn("{% if signals.quarantined %}", banner)
        self.assertIn("{{ signals.quarantined }}", banner)
        self.assertNotIn("job.", banner)


if __name__ == "__main__":
    unittest.main()
