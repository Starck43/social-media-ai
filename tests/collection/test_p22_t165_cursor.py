"""Offline scheduled-search calendar and provider pagination contracts."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import task_run_social
from app.services.execution_plan_contracts import Step, Trigger
from app.services.social.vk_client import VKClient, VKSelectedRequestError
from app.types import SourceType

__source_only__ = True
UTC = timezone.utc


def _schedule(window, zone):
    step = Step(name="read", operation="social.collect", window=window)
    plan = SimpleNamespace(
        steps=(step,), social_plan=None, trigger=Trigger(type="schedule", cron="0 9 * * *", timezone=zone)
    )
    return plan, step


def test_long_outage_restarts_at_verified_boundary_outside_rolling_window():
    plan, step = _schedule({"type": "rolling", "days": 2}, "Asia/Tokyo")
    failed = datetime(2025, 3, 1, 17, tzinfo=UTC)
    start = task_run_social.scheduled_search_start(plan, failed)
    assert start == datetime(2025, 2, 28, 15, tzinfo=UTC)
    recovered = datetime(2025, 5, 28, 16, tzinfo=UTC)
    launches = 0
    while start < recovered and launches < 14:
        # New process and freshly materialized plan on every launch.
        context = SimpleNamespace(plan=plan, effective_at=recovered, uncovered_at=start)
        left, end, target = task_run_social._scheduled_window(context, step)
        assert target == recovered and left == start and left < end <= left + timedelta(days=7)
        start = datetime.fromisoformat(end.isoformat())
        launches += 1
    assert launches == 13 and start == recovered


@pytest.mark.parametrize(("day", "hours"), [("2025-03-09", 23), ("2025-11-02", 25)])
def test_fixed_range_is_half_open_in_saved_zone(day, hours):
    plan, step = _schedule({"type": "fixed", "start": day, "end": day}, "America/New_York")
    context = SimpleNamespace(plan=plan, effective_at=datetime(2025, 12, 5, tzinfo=UTC), uncovered_at=None)
    start, end, target = task_run_social._scheduled_window(context, step)
    assert end == target and end - start == timedelta(hours=hours)


START = datetime(2025, 2, 1, tzinfo=UTC)
END = START + timedelta(days=1)


def _client_source(limit=2):
    platform = SimpleNamespace(params={"api_version": "5.199"}, platform_type="vk")
    source = SimpleNamespace(
        external_id="search",
        source_type=SourceType.SEARCH,
        params={"collection": {"limit": limit}, "query": "example"},
        last_checked=None,
        search_bounds=(START, END),
    )
    return VKClient(platform), source


def _post(post_id, when):
    return {"id": post_id, "owner_id": -3, "date": int(when.timestamp()), "text": "example"}


@pytest.mark.asyncio
async def test_vk_cursor_pages_overlap_and_exact_cap_is_exhausted(monkeypatch):
    client, source = _client_source()
    calls = []

    async def provider(method, params):
        assert method == "newsfeed.search" and params["q"] == "example"
        assert params["start_time"] == START.timestamp() and params["end_time"] == END.timestamp()
        calls.append(params)
        if len(calls) == 1:
            assert params["offset"] == 0
            return {"response": {"items": [_post(3, END), _post(2, END - timedelta(seconds=1))], "next_from": "page2"}}
        assert len(calls) == 2 and params["start_from"] == "page2" and "offset" not in params
        return {"response": {"items": [_post(2, END - timedelta(seconds=1)), _post(1, START)]}}

    monkeypatch.setattr(client, "_make_request", provider)
    posts = await client._scheduled_posts(source, "newsfeed.search")
    assert len(calls) == 2
    assert [(item["id"], item["date"]) for item in posts] == [("2", END - timedelta(seconds=1)), ("1", START)]


@pytest.mark.asyncio
async def test_page_budget_before_any_eligible_rows_does_not_certify_empty(monkeypatch):
    client, source = _client_source()
    monkeypatch.setattr(settings, "SOCIAL_MAX_PAGES", 1)

    async def provider(method, params):
        assert method == "newsfeed.search" and params["offset"] == 0
        return {"response": {"items": [_post(3, END)], "total_count": 10}}

    monkeypatch.setattr(client, "_make_request", provider)
    assert await client._scheduled_posts(source, "newsfeed.search") == []
    assert source.search_full is True


@pytest.mark.parametrize("page", [{}, {"items": [], "total_count": 5}, {"items": [{"date": 1}]}])
@pytest.mark.asyncio
async def test_invalid_or_partial_response_fails_closed(monkeypatch, page):
    client, source = _client_source()

    async def provider(method, params):
        assert method == "newsfeed.search" and params["offset"] == 0
        return {"response": page}

    monkeypatch.setattr(client, "_make_request", provider)
    with pytest.raises(VKSelectedRequestError):
        await client._scheduled_posts(source, "newsfeed.search")


@pytest.mark.asyncio
async def test_telegram_filtered_page_is_not_an_empty_receipt():
    from unittest.mock import AsyncMock

    from app.services.social.telegram_grant_access import source_grant_selection
    from app.services.social.telegram_runtime import _history

    source = SimpleNamespace(
        id=1,
        tenant_id=2,
        platform_id=3,
        external_id="search:4",
        owner_user_id=4,
        source_type=SourceType.SEARCH,
        params={
            "telegram_authorization": {"grant_id": 5, "authorization_revision": 1},
            "cli_dates": {"start_date": START.isoformat(), "end_date": (END - timedelta(milliseconds=1)).isoformat()},
        },
        search_bounds=(START, END),
    )

    class Client:
        async def get_me(self):
            return SimpleNamespace(id=4, bot=False)

        async def iter_messages(self, target, **kwargs):
            assert target is None and kwargs == {"search": "example", "limit": 3, "wait_time": 0, "offset_date": END}
            for number in (3, 2, 1):
                yield SimpleNamespace(id=number, chat_id=7, date=START, text="example")

    fence = SimpleNamespace(
        _pin=SimpleNamespace(selection=source_grant_selection(source)), _subject_key="4", _inspect=AsyncMock()
    )
    assert await _history(Client(), fence, source, 2, search_query="example") == []
    assert source.search_full and fence._inspect.await_count >= 4
