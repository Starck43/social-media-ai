"""Synthetic Yandex 360 Calendar reads, including the pinned transport boundary."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest

from app.integrations.calendar import transport
from app.integrations.calendar.yandex_rest import YandexRestCalendar
from app.services.calendar.contracts import CalendarError, ReauthRequired

API = "https://cloud-api.yandex.net/v1/calendar"
TOKEN = "synthetic-grant"
CALENDAR = "019eb15f-5bb9-7a98-b605-e9a81961f7c4"
OTHER = "11111111-2222-3333-4444-555555555555"
EVENT = "123e4567-e89b-12d3-a456-426655440000"
SELECTED = {"calendar_id": CALENDAR, "name": "Work", "capabilities": {"can_create_events": True}}
START = datetime(2026, 3, 1, tzinfo=timezone.utc)
END = START + timedelta(days=31)
OCCURRENCE = "2026-03-04T10:00:00"
MEETING = {
    "event_id": EVENT,
    "calendars": [{"calendar_id": CALENDAR}],
    "recurrence_id": OCCURRENCE,
    "summary": "Standup",
    "start": {"date_time": OCCURRENCE, "time_zone": "Europe/Moscow"},
    "end": {"date_time": "2026-03-04T10:30:00", "time_zone": "Europe/Moscow"},
    "updated_at": "2026-03-01T10:00:00Z",
    "conference": {"conference_data": {"connections": [{"password": "private"}]}},
}
ALL_DAY = {**MEETING, "start": {"date": "2026-03-04"}, "end": {"date": "2026-03-05"}}
HEADERS = {"Authorization": "OAuth " + TOKEN, "Accept": "application/json"}


def adapter(*responses):
    network = AsyncMock()
    network.request.side_effect = [httpx.Response(200, json=r) if isinstance(r, dict) else r for r in responses]
    return YandexRestCalendar(TOKEN, CALENDAR, transport=network), network.request


@pytest.mark.asyncio
async def test_discover_paginates_in_provider_order_and_exposes_only_choice_fields():
    network = AsyncMock()
    network.request.side_effect = [
        httpx.Response(200, json={"items": [{"calendar_id": OTHER, "name": "Shared"}], "iteration_key": "NDU2"}),
        httpx.Response(200, json={"items": [{**SELECTED, "user_settings": {"display_order": 1}}]}),
    ]
    calendars = await YandexRestCalendar(TOKEN, transport=network).discover()
    assert calendars == [
        {"id": CALENDAR, "label": "Work", "primary": False, "can_create_events": True},
        {"id": OTHER, "label": "Shared", "primary": False},
    ]
    for call, params in zip(
        network.request.await_args_list, [{"limit": 100}, {"limit": 100, "iteration_key": "NDU2"}], strict=True
    ):
        assert call.args == ("GET", API + "/user-calendars")
        assert call.kwargs == {"headers": HEADERS, "params": params}


@pytest.mark.asyncio
async def test_range_uses_pinned_https_preserves_filters_and_keeps_distinct_occurrences(monkeypatch):
    second = {
        **MEETING,
        "recurrence_id": "2026-03-11T10:00:00",
        "start": {"date_time": "2026-03-11T07:00:00", "time_zone": "UTC"},
        "end": {"date_time": "2026-03-11T07:30:00", "time_zone": "UTC"},
    }
    responses = iter([SELECTED, {"items": [MEETING], "iteration_key": "NDU2"}, {"items": [second]}])
    wires = []

    def acquire(host, port, *, policy):
        assert (host, port) == ("cloud-api.yandex.net", 443)
        return SimpleNamespace(addresses=["203.0.113.10"], host=host)

    async def open_connection(address, port, **kwargs):
        assert (address, port) == ("203.0.113.10", 443)
        assert kwargs["server_hostname"] == "cloud-api.yandex.net" and kwargs["ssl"].check_hostname
        data = json.dumps(next(responses)).encode()
        reader = asyncio.StreamReader()
        reader.feed_data(f"HTTP/1.1 200 OK\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
        reader.feed_eof()
        writer = SimpleNamespace(write=wires.append, drain=AsyncMock(), close=lambda: None, wait_closed=AsyncMock())
        return reader, writer

    monkeypatch.setattr(transport, "acquire_outbound_target", acquire)
    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    result = await YandexRestCalendar(TOKEN, CALENDAR).range_events(start=START, end=END)
    assert result == {
        "complete": True,
        "items": [
            {"title": "Standup", "when": "2026-03-04T10:00:00+03:00", "id": EVENT + "@" + OCCURRENCE},
            {"title": "Standup", "when": "2026-03-11T07:00:00+00:00", "id": EVENT + "@" + second["recurrence_id"]},
        ],
    }
    assert len(wires) == 3
    assert wires[0].startswith(f"GET /v1/calendar/user-calendars/{CALENDAR} HTTP/1.1\r\n".encode())
    for wire in wires:
        assert wire.count(TOKEN.encode()) == 1
        assert f"Authorization: OAuth {TOKEN}\r\n".encode() in wire
        assert b"Host: cloud-api.yandex.net\r\n" in wire
    params = {
        "limit": ["100"],
        "from": ["2026-03-01T00:00:00Z"],
        "to": ["2026-04-01T00:00:00Z"],
        "calendar_ids": [CALENDAR],
        "time_zone": ["UTC"],
    }
    for wire in wires[1:]:
        assert wire.startswith(b"GET /v1/calendar/events?")
        assert parse_qs(wire.split(b" ")[1].split(b"?")[1].decode()) == params
        params["iteration_key"] = ["NDU2"]


@pytest.mark.asyncio
async def test_pull_then_read_preserves_occurrence_identity_and_discards_conference_secrets():
    calendar, request = adapter(SELECTED, {"items": [MEETING]}, MEETING)
    events, cursor = await calendar.pull("stale-cursor")
    assert cursor is None and len(events) == 1
    item = events[0]
    assert item["external_id"] == EVENT + "@" + OCCURRENCE and item["deleted"] is False
    assert item["etag"] == MEETING["updated_at"]
    assert item["payload"]["start"] == {"dateTime": "2026-03-04T10:00:00+03:00", "timeZone": "Europe/Moscow"}
    assert "private" not in repr(item)
    filters = request.await_args.kwargs["params"]
    assert filters["calendar_ids"] == CALENDAR and "iteration_key" not in filters
    assert datetime.fromisoformat(filters["to"]) - datetime.fromisoformat(filters["from"]) == timedelta(days=120)
    assert await calendar.read(item["external_id"]) == item
    request.assert_awaited_with("GET", API + "/events/" + EVENT, headers=HEADERS, params={"recurrence_id": OCCURRENCE})


@pytest.mark.asyncio
async def test_civil_dates_preserved_in_inventory_without_inventing_a_timezone():
    calendar, request = adapter(SELECTED, {"items": [ALL_DAY]}, SELECTED, {"items": [ALL_DAY]})
    with pytest.raises(CalendarError, match="calendar_range_unavailable"):
        await calendar.range_events(start=START, end=END)
    events, _ = await calendar.pull()
    assert events[0]["payload"]["start"] == {"date": "2026-03-04"}
    assert request.await_count == 4


@pytest.mark.asyncio
async def test_partial_range_is_flagged_and_sync_never_returns_a_partial_page():
    page = {"items": [MEETING], "iteration_key": "next"}
    calendar, request = adapter(SELECTED, page, SELECTED, page, httpx.Response(503, text=TOKEN))
    result = await calendar.range_events(start=START, end=END, max_pages=1)
    assert not result["complete"] and len(result["items"]) == 1
    with pytest.raises(CalendarError, match="^source_unavailable$"):
        await calendar.pull()
    assert request.await_count == 5 and request.await_args.kwargs["params"]["iteration_key"] == "next"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        {"event_id": OTHER},
        {"recurrence_id": None},
        {"calendars": [{"calendar_id": OTHER}]},
        {"calendars": None},
        {"start": {"date_time": OCCURRENCE}},
        {"end": {"date": "2026-03-04"}},
        {"summary": "echo " + TOKEN},
    ],
)
async def test_individual_read_requires_selected_calendar_and_exact_occurrence(bad):
    calendar, request = adapter({**MEETING, **bad})
    with pytest.raises(CalendarError, match="^invalid_calendar_response$"):
        await calendar.read(EVENT + "@" + OCCURRENCE)
    request.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"items": None},
        {"items": [SELECTED, SELECTED]},
        {"items": [{**SELECTED, "name": TOKEN}]},
        {"items": [], "iteration_key": TOKEN},
        {"items": [], "iteration_key": ["next"]},
        httpx.Response(200, content=b'{"items": [1], "items": []}'),
    ],
)
async def test_malformed_discovery_never_becomes_successful_empty_calendar(bad):
    calendar, request = adapter(bad)
    with pytest.raises(CalendarError, match="^invalid_calendar_response$"):
        await calendar.discover()
    request.assert_awaited_once()


@pytest.mark.asyncio
async def test_paging_loop_and_limit_fail_closed():
    repeated = {"items": [], "iteration_key": "next"}
    calendar, request = adapter(repeated, repeated)
    with pytest.raises(CalendarError, match="invalid_calendar_response"):
        await calendar.discover()
    assert request.await_count == 2
    calendar, request = adapter(SELECTED, *({"items": [], "iteration_key": str(i)} for i in range(10)))
    with pytest.raises(CalendarError, match="calendar_page_limit"):
        await calendar.pull()
    assert request.await_count == 11


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,code",
    [
        (401, "reauth"),
        (403, "reauth"),
        (404, "calendar_unavailable"),
        (429, "calendar_rate_limited"),
        (500, "source_unavailable"),
    ],
)
async def test_unavailable_calendar_does_not_look_empty_or_expose_provider_details(status, code):
    calendar, request = adapter(httpx.Response(status, text=TOKEN))
    with pytest.raises(CalendarError) as error:
        await calendar.pull()
    assert str(error.value) == code and isinstance(error.value, ReauthRequired) == (status in (401, 403))
    request.assert_awaited_once_with("GET", API + "/user-calendars/" + CALENDAR, headers=HEADERS, params=None)


@pytest.mark.asyncio
async def test_unsafe_inputs_rejected_before_network():
    calendar, request = adapter()
    with pytest.raises(ValueError, match="invalid_calendar_range"):
        await calendar.range_events(start=START, end=END, max_pages=4)
    with pytest.raises(CalendarError):
        await calendar.read(EVENT + "@../other")
    with pytest.raises(CalendarError):
        await YandexRestCalendar(TOKEN, "../other", transport=AsyncMock()).pull()
    with pytest.raises(ReauthRequired):
        YandexRestCalendar(TOKEN + "\r\n", CALENDAR)
    request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,params",
    [
        ("DELETE", "/events/" + EVENT, None),
        ("GET", "/events", {"limit": 100}),
        ("GET", "/events/" + EVENT, {"recurrence_id": "x&y"}),
        ("GET", "/events/" + EVENT + "?token=private", None),
        ("GET", "/user-calendars", {"limit": 100, "token": TOKEN}),
        ("GET", "/user-calendars/" + CALENDAR + "/../events", None),
        ("GET", "/user-calendars", {"limit": 100, "iteration_key": "x" * 2049}),
    ],
)
async def test_rest_boundary_denies_unscoped_reads_and_unexpected_methods(monkeypatch, method, path, params):
    monkeypatch.setattr(transport, "acquire_outbound_target", lambda *_a, **_k: pytest.fail("unexpected egress"))
    with pytest.raises(CalendarError, match="invalid_calendar_url"):
        await transport.CalendarTransport().request(method, API + path, params=params)
