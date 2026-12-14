"""Prepared source-isolated cancellation tests; owner execution only.

Reuses existing session doubles without running their test cases. No app,
DB, provider or server startup. Real locking is covered in the separate DB file.
"""

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import test_job_claim_outcomes as manager_fixtures

CLAIMS = manager_fixtures.CLAIMS


class CancelManagerTests(unittest.IsolatedAsyncioTestCase):
    setUp = manager_fixtures.ManagerBoundaryTests.setUp

    async def project(self, *args, **kwargs):
        self.fail("Cancellation must not call the legacy Task projection")

    async def test_matching_snapshot_returns_only_after_commit_and_preserves_evidence(self):
        before = vars(self.stored).copy()
        requested_at = datetime.now(timezone.utc)
        self.assertTrue(await self.manager.cancel_running(self.claim))
        self.assertTrue(self.committed)
        self.assertTrue(self.queries[0].locked)
        self.assertEqual((self.stored.status, self.stored.error), ("failed", "Cancelled by operator"))
        self.assertGreaterEqual(self.stored.finished_at, requested_at)
        self.assertIsNotNone(self.stored.finished_at.utcoffset())
        for key, value in before.items():
            if key not in {"status", "error", "finished_at"}:
                self.assertEqual(getattr(self.stored, key), value, key)
        self.manager._record_task_result.assert_not_awaited()

    async def test_every_identity_component_and_running_status_is_required(self):
        for changes in (
            {"id": 8},
            {"tenant_id": 32},
            {"job_type": "reflect"},
            {"agent_task_id": None},
            {"attempts": 3},
            {"started_at": self.claim.started_at + timedelta(seconds=1)},
            {"status": "done"},
            {"status": "pending"},
            {"status": "failed"},
        ):
            with self.subTest(changes=changes):
                self.stored = manager_fixtures.row(**changes)
                before = vars(self.stored).copy()
                self.assertFalse(await self.manager.cancel_running(self.claim))
                self.assertEqual(vars(self.stored), before)
        self.stored = None
        self.assertFalse(await self.manager.cancel_running(self.claim))

    async def test_scope_missing_or_foreign_fails_before_session(self):
        for tenant in (None, 32):
            self.tenant_id = tenant
            with self.assertRaises(self.TenantError):
                await self.manager.cancel_running(self.claim)
        self.assertEqual(self.sessions, 0)

    async def test_bypass_still_requires_concrete_matching_tenant(self):
        self.bypass = True
        self.tenant_id = None
        self.stored.tenant_id = 32
        self.assertFalse(await self.manager.cancel_running(self.claim))
        self.assertEqual(self.stored.status, "running")

    async def test_heartbeat_is_not_generation(self):
        self.stored.locked_at += timedelta(minutes=1)
        self.assertTrue(await self.manager.cancel_running(self.claim))

    async def test_invalid_snapshot_is_rejected_before_session(self):
        with self.assertRaises(ValueError):
            await self.manager.cancel_running(SimpleNamespace(id=7))
        self.assertEqual(self.sessions, 0)

    async def test_commit_exception_is_not_success_or_loss_and_never_retried(self):
        before = vars(self.stored).copy()
        self.commit_error = ConnectionError("commit uncertain")
        with self.assertRaisesRegex(ConnectionError, "commit uncertain"):
            await self.manager.cancel_running(self.claim)
        self.assertEqual(self.sessions, 1)
        self.assertEqual(vars(self.stored), before)  # This double models rollback, not ACK loss.


# Retired /jobs POST tests now exercise the real console and manager under
# PostgreSQL in tests/admin/test_p22_t82_job_controls.py, including generation
# changes between confirmation and POST. No global cancellation bypass remains.


if __name__ == "__main__":
    unittest.main()
