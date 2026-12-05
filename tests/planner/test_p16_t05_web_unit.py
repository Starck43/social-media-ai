"""Event worker notification behavior with explicit no-DB fakes."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event
from sqlalchemy.engine.interfaces import Dialect

__source_only__ = True


@pytest.fixture(autouse=True)
def no_database():
    def forbid(*args, **kwargs):
        raise AssertionError("real database forbidden")

    event.listen(Dialect, "do_connect", forbid)
    yield
    event.remove(Dialect, "do_connect", forbid)


@pytest.mark.asyncio
async def test_worker_skipped_outcome_produces_no_notification(monkeypatch):
    from app.jobs.claim_outcomes import JobClaim, JobOutcomeReceipt, OutcomeAck
    from app.jobs.dispatcher import _post_ordinary_outcome

    notify = AsyncMock()
    monkeypatch.setattr("app.jobs.dispatcher._notify_job_result", notify)
    claim = JobClaim(1, 7, "planner.events.daily", 4, 1, datetime.now(timezone.utc))
    receipt = JobOutcomeReceipt(
        claim, OutcomeAck.DONE, result={"status": "skipped", "reason": "disabled", "created": 0}
    )
    assert await _post_ordinary_outcome(receipt) == receipt
    notify.assert_not_awaited()


