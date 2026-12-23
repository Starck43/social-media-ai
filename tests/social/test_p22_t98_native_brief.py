"""Native local time/signature contracts; no storage, providers or server."""

from dataclasses import replace
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from app.core.config import Settings, settings
from app.jobs.claim_outcomes import JobClaim
from app.jobs.progress import ProgressSession, bind, unbind
from app.services.social.brief_schedule import configure
from app.services.social.brief_writer import _require_claim
from app.services.social.native_brief_intent import NativeIntent, next_local_due, sign_intent, verify_intent
from app.services.social.native_morning_brief import admit_due, handle_native_brief

__source_only__ = True
UTC = timezone.utc


def _definition(zone="Europe/Kirov", local="09:00", days=2):
    return configure(1, 2, local_time=local, timezone_name=zone, days=days, channel="inbox", notify_confirmed=True)


@pytest.mark.parametrize(
    "after, expected",
    [
        ("2025-03-29T09:00:00+00:00", "2025-03-31T00:30:00+00:00"),  # Skip the nonexistent 02:30 on Sunday.
        ("2025-10-25T09:00:00+00:00", "2025-10-26T00:30:00+00:00"),  # First fold only.
        ("2025-10-26T00:30:00+00:00", "2025-10-27T01:30:00+00:00"),  # Never take the second fold.
    ],
)
def test_dst_gap_and_repeated_local_day(after, expected):
    schedule = _definition("Europe/Berlin", "02:30")
    assert next_local_due(schedule, datetime.fromisoformat(after)) == datetime.fromisoformat(expected)


def test_v2_exact_recipient_revision_and_anchor_after_utc_midnight():
    schedule = _definition()
    due = datetime(2025, 12, 14, 6, tzinfo=UTC)
    delayed = datetime(2025, 12, 15, 0, 3, tzinfo=UTC)
    intent = NativeIntent(9, 2, 31, schedule, due)
    assert due < delayed < next_local_due(schedule, due)
    token = sign_intent(intent)
    decoded = verify_intent(token, tenant_id=1, user_id=2)
    assert decoded == intent and decoded.window == (date(2025, 12, 13), date(2025, 12, 14))
    assert verify_intent(token, tenant_id=1, user_id=3) is None
    assert verify_intent(token, tenant_id=2, user_id=2) is None
    assert verify_intent(token + "bad", tenant_id=1, user_id=2) is None
    assert verify_intent(sign_intent(replace(intent, due_at=delayed)), tenant_id=1, user_id=2) is None
    with pytest.raises(ValueError, match="consent"):
        sign_intent(replace(intent, schedule=replace(schedule, notify_confirmed=False)))


def test_a_later_selector_generation_cannot_reuse_a_native_claim():
    # The bounded pilot has one native tenure, not a second enrollment.
    claim = JobClaim(7, 1, "social.brief.native", None, 1, datetime.now(UTC))
    selector = SimpleNamespace(tenant_id=1, claim_job_id=7, generation=1, claim_generation=1)
    capture = bind(ProgressSession(claim))
    try:
        assert _require_claim(selector, 7) == claim
        selector.generation = selector.claim_generation = 3
        with pytest.raises(PermissionError, match="brief_writer_stale_generation"):
            _require_claim(selector, 7)
    finally:
        unbind(capture)


async def test_default_flag_fences_admission_and_worker_before_sql(monkeypatch):
    assert Settings.model_fields["NATIVE_MORNING_BRIEF_ENABLED"].default is False
    monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", False)
    now = datetime.now(UTC)
    assert await admit_due(1, now, now=now) is None
    assert await handle_native_brief({"notification_id": 1}) == {"status": "skipped", "reason": "native_brief_disabled"}


async def test_legacy_configuration_cannot_bypass_an_unmigrated_ownership_table(monkeypatch):
    # Only the historical fixture exercises the delivery protocol behind the T101 hold.
    monkeypatch.setattr("app.tasks.schedule_storage.PAUSED_DELIVERY_JOBS", frozenset())
    from unittest.mock import AsyncMock

    from sqlalchemy.exc import ProgrammingError

    from app.core import database
    from app.core.access_catalog import workspace_grants
    from app.core.permissions import permission_scope
    from app.core.tenant_context import tenant_scope
    from app.models import MorningBriefSettings
    from app.models.managers.job_manager import JobManager
    from app.services.social.brief_schedule import configure_schedule

    class BeforeMigration:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def scalar(self, query):
            assert query.get_final_froms() == [MorningBriefSettings.__table__]
            raise ProgrammingError(str(query), {}, RuntimeError("relation missing on prior schema"))

        commit = AsyncMock()
        rollback = AsyncMock()

    db = BeforeMigration()
    lock = AsyncMock()
    monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", False)
    monkeypatch.setattr(JobManager, "lock_source_admission", lock)
    monkeypatch.setattr(database, "async_session_maker", lambda: db)
    with (
        tenant_scope(7),
        permission_scope(SimpleNamespace(id=11, is_active=True), member_grants=workspace_grants("owner")),
    ):
        with pytest.raises(ProgrammingError, match="relation missing on prior schema"):
            await configure_schedule(7, 11, local_time="09:00", timezone_name="UTC", days=2, channel="inbox")
    lock.assert_awaited_once_with(db, 7)
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
