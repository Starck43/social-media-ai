"""Native local time/signature contracts; no storage, providers or server."""

from dataclasses import replace
from datetime import date, datetime, timezone

import pytest

from app.core.config import Settings, settings
from app.services.social.brief_schedule import configure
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


async def test_default_flag_fences_admission_and_worker_before_sql(monkeypatch):
    assert Settings.model_fields["NATIVE_MORNING_BRIEF_ENABLED"].default is False
    monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", False)
    now = datetime.now(UTC)
    assert await admit_due(1, now, now=now) is None
    assert await handle_native_brief({"notification_id": 1}) == {"status": "skipped", "reason": "native_brief_disabled"}
