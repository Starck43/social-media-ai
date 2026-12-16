"""Validate the deployed v1 window and nested config without a task or database."""

from datetime import date

import pytest
from itsdangerous import URLSafeSerializer

from app.core.config import settings
from app.services.social.brief_history import _decode

__source_only__ = True


def _signed(*, schedule=None, window=None):
    config = {
        "tenant_id": 7,
        "task_id": 81,
        "user_id": 19,
        "kind": "social_morning_brief",
        "local_time": "09:00",
        "timezone": "Europe/Kirov",
        "days": 2,
        "channel": "inbox",
        "notify_confirmed": False,
        **(schedule or {}),
    }
    inner = URLSafeSerializer(settings.SECRET_KEY, salt="social-morning-brief-schedule-v1").dumps(config)
    return URLSafeSerializer(settings.SECRET_KEY, salt="social-morning-brief-window-v1").dumps(
        {
            "tenant_id": 7,
            "task_id": 81,
            "user_id": 19,
            "schedule_token": inner,
            "start": "2026-12-13",
            "end": "2026-12-14",
            **(window or {}),
        }
    )


def test_exact_v1_window_keeps_original_dates_and_identity():
    token = _signed()
    window = _decode(token, tenant_id=7, user_id=19)
    assert (window.original_task_id, window.start, window.end) == (81, date(2026, 12, 13), date(2026, 12, 14))
    assert window.query() == {"tz": "Europe/Kirov", "days": "2", "start": "2026-12-13", "end": "2026-12-14"}
    assert _decode(token, tenant_id=8, user_id=19) is None
    assert _decode(token, tenant_id=7, user_id=20) is None
    assert _decode(token + "broken", tenant_id=7, user_id=19) is None


@pytest.mark.parametrize(
    "inner,outer",
    [
        ({"task_id": 82}, {}),
        ({"user_id": 20}, {}),
        ({"tenant_id": 8}, {}),
        ({"timezone": "Missing/Zone"}, {}),
        ({"days": 1}, {}),
        ({}, {"start": "20261213"}),
        ({}, {"end": "2026-12-12"}),
        ({}, {"task_id": True}),
        ({}, {"new_field": 1}),
        ({}, {"schedule_token": "not-a-signed-config"}),
    ],
)
def test_unknown_history_is_not_a_live_schedule_fallback(inner, outer):
    assert _decode(_signed(schedule=inner, window=outer), tenant_id=7, user_id=19) is None
