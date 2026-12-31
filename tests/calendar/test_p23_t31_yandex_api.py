"""One-shot Yandex Calendar REST delivery at the network boundary, with synthetic grants only."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.integrations.calendar import transport
from app.services.calendar.contracts import CalendarError, EventInput, ReauthRequired, WriteRefused

BASE = "https://cloud-api.yandex.net/v1/calendar"
CALENDAR = "019eb15f-5bb9-7a98-b605-e9a81961f7c4"
EVENT = "123e4567-e89b-12d3-a456-426655440000"
TOKEN = "synthetic-grant"
SCOPE = "calendar:calendars.read calendar:events.read calendar:events.write"
WRITABLE = {"calendar_id": CALENDAR, "capabilities": {"can_create_events": True}}


def event(**changes):
    data = dict(title="Проверка", start="2026-10-01T10:00:00Z", end="2026-10-01T11:00:00Z", timezone="Europe/Moscow")
    return EventInput(**{**data, **changes})


def creator(network, *, token=TOKEN, scope=SCOPE, calendar_id=CALENDAR):
    from app.integrations.calendar.yandex_api import YandexEventCreator

    return YandexEventCreator(token, calendar_id, scope=scope, transport=network)


@pytest.mark.asyncio
async def test_real_transport_sends_only_chosen_calendar_and_confirmed_fields(monkeypatch):
    wires = []
    responses = iter(((200, WRITABLE), (201, {"event_id": EVENT, "organizer": "private@example.test"})))

    def acquire(host, port, *, policy):
        assert (host, port) == ("cloud-api.yandex.net", 443)
        return SimpleNamespace(addresses=["203.0.113.10"], host=host)

    async def open_connection(address, port, **kwargs):
        assert (address, port) == ("203.0.113.10", 443)
        assert kwargs["server_hostname"] == "cloud-api.yandex.net" and kwargs["ssl"].check_hostname
        status, data = next(responses)
        payload = json.dumps(data).encode()
        reader = asyncio.StreamReader()
        reader.feed_data(
            f"HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n".encode()
            + payload
        )
        reader.feed_eof()
        writer = SimpleNamespace(write=wires.append, drain=AsyncMock(), close=lambda: None, wait_closed=AsyncMock())
        return reader, writer

    monkeypatch.setattr(transport, "acquire_outbound_target", acquire)
    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    receipt = await creator(None).create(event())
    assert receipt == {"external_id": EVENT, "etag": None}
    assert len(wires) == 2
    assert wires[0].startswith(f"GET /v1/calendar/user-calendars/{CALENDAR} HTTP/1.1\r\n".encode())
    assert wires[1].startswith(b"POST /v1/calendar/events HTTP/1.1\r\n")
    for wire in wires:
        assert wire.count(TOKEN.encode()) == 1
        assert f"Authorization: OAuth {TOKEN}\r\n".encode() in wire
        assert b"Host: cloud-api.yandex.net\r\n" in wire
    assert json.loads(wires[1].split(b"\r\n\r\n", 1)[1]) == {
        "calendar_id": CALENDAR,
        "summary": "Проверка",
        "start": {"date_time": "2026-10-01T13:00:00", "time_zone": "Europe/Moscow"},
        "end": {"date_time": "2026-10-01T14:00:00", "time_zone": "Europe/Moscow"},
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"scope": SCOPE.rsplit(" ", 1)[0]},
        {"scope": "calendar:all"},
        {"scope": SCOPE + " mail:imap_ro"},
        {"calendar_id": ""},
        {"calendar_id": "/calendars/private/events-default/"},
        {"calendar_id": "primary"},
        {"token": ""},
        {"token": TOKEN + "\r\nInjected: data"},
    ],
)
@pytest.mark.asyncio
async def test_invalid_grant_or_destination_never_uses_network(kwargs):
    network = AsyncMock()
    with pytest.raises(CalendarError):
        await creator(network, **kwargs).create(event())
    network.request.assert_not_awaited()


@pytest.mark.parametrize(
    "fields",
    [
        {"start": "2026-10-02", "end": "2026-10-03"},
        {"recurrence": ["RRULE:FREQ=DAILY"]},
        {"description": "private"},
        {"location": "private"},
        {"start": "2026-10-01T10:00:00.5Z"},
        {"start": "2026-10-25T00:10:00Z", "end": "2026-10-25T00:50:00Z", "timezone": "Europe/Berlin"},
    ],
)
@pytest.mark.asyncio
async def test_non_task_or_ambiguous_times_rejected_before_network(fields):
    network = AsyncMock()
    with pytest.raises(CalendarError):
        await creator(network).create(event(**fields))
    network.request.assert_not_awaited()


@pytest.mark.parametrize(
    "data",
    [
        {**WRITABLE, "calendar_id": EVENT},
        {},
        {"calendar_id": CALENDAR, "capabilities": {"can_create_events": 1}},
        {"calendar_id": CALENDAR, "capabilities": {"can_create_events": False, "can_edit_events": True}},
    ],
)
@pytest.mark.asyncio
async def test_exact_calendar_and_explicit_create_capability_are_required(data):
    network = AsyncMock()
    network.request.return_value = httpx.Response(200, json=data)
    with pytest.raises(CalendarError):
        await creator(network).create(event())
    assert network.request.await_count == 1
    assert network.request.await_args.args == ("GET", f"{BASE}/user-calendars/{CALENDAR}")


@pytest.mark.parametrize(
    "response,refused",
    [
        (httpx.Response(401), True),
        (httpx.Response(403), True),
        (httpx.Response(429), False),
        (httpx.Response(500, text=TOKEN), False),
        (TimeoutError(TOKEN), False),
        (httpx.Response(200, json={"event_id": EVENT}), False),
        (httpx.Response(201, content=b"{"), False),
        (httpx.Response(201, json={"ical_uid": EVENT}), False),
        (httpx.Response(201, json={"event_id": TOKEN}), False),
        (httpx.Response(201, json={"event_id": EVENT, "calendar_id": EVENT}), False),
        (httpx.Response(201, json={"event_id": "../events"}), False),
    ],
)
@pytest.mark.asyncio
async def test_refusal_and_unknown_outcome_never_repost_or_expose_provider_input(response, refused):
    network = AsyncMock()
    network.request.side_effect = [httpx.Response(200, json=WRITABLE), response]
    with pytest.raises(CalendarError) as exc:
        await creator(network).create(event())
    assert isinstance(exc.value, WriteRefused) is refused
    assert isinstance(exc.value, ReauthRequired) is refused
    assert TOKEN not in str(exc.value)
    assert [call.args for call in network.request.await_args_list] == [
        ("GET", f"{BASE}/user-calendars/{CALENDAR}"),
        ("POST", f"{BASE}/events"),
    ]


@pytest.mark.parametrize(
    "method, url",
    [
        ("GET", BASE + "/events"),
        ("POST", BASE + "/events?x=y"),
        ("DELETE", BASE + "/events"),
        ("POST", "https://cloud-api.yandex.net/v1/disk/resources"),
        ("GET", BASE + "/user-calendars/../events"),
    ],
)
@pytest.mark.asyncio
async def test_transport_does_not_grant_other_yandex_endpoints(monkeypatch, method, url):
    monkeypatch.setattr(transport, "acquire_outbound_target", lambda *_a, **_k: pytest.fail("unexpected egress"))
    with pytest.raises(CalendarError):
        await transport.CalendarTransport().request(method, url)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_denied_calendar_lookup_is_not_a_post_refusal(status):
    network = AsyncMock()
    network.request.return_value = httpx.Response(status, text=TOKEN)
    with pytest.raises(ReauthRequired) as exc:
        await creator(network).create(event())
    assert not isinstance(exc.value, WriteRefused) and TOKEN not in str(exc.value)
    assert network.request.await_count == 1
    assert network.request.await_args.args == ("GET", f"{BASE}/user-calendars/{CALENDAR}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        '{"event_id":"' + EVENT + '","event_id":"' + CALENDAR + '"}',
        json.dumps({"event_id": EVENT}),
    ],
)
async def test_duplicate_receipt_field_or_echoed_uuid_shaped_grant_is_never_a_receipt(body):
    network = AsyncMock()
    network.request.side_effect = [
        httpx.Response(200, json=WRITABLE),
        httpx.Response(201, content=body),
    ]
    with pytest.raises(CalendarError) as exc:
        await creator(network, token=EVENT).create(event())
    assert not isinstance(exc.value, WriteRefused) and EVENT not in str(exc.value)
    assert network.request.await_count == 2
