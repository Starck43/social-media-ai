"""Yandex Calendar creation with synthetic provider and pinned transport responses."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.integrations.calendar import transport
from app.integrations.calendar.yandex_create_calendar import create_calendar, validate_name
from app.services.calendar.contracts import CalendarError

URL = "https://cloud-api.yandex.net/v1/calendar/calendars"
CALENDAR_ID = "019eb15f-5bb9-7a98-b605-e9a81961f7c4"
NAME = "Дежурства 🗓"
TOKEN = "synthetic-calendar-write-grant"
HEADERS = {"Accept": "application/json", "Authorization": "OAuth " + TOKEN, "Content-Type": "application/json"}


@pytest.mark.parametrize("name", [None, "", "   ", "x" * 501, "New\n", "Bad\x00name", "Bad\ud800name"])
def test_invalid_name_preflight(name):
    with pytest.raises(CalendarError, match="^calendar_name_invalid$"):
        validate_name(name)


@pytest.mark.asyncio
async def test_creation_uses_one_pinned_post(monkeypatch):
    wires = []
    targets = []

    def acquire(host, port, *, policy):
        assert (host, port, policy.allowed_hosts) == ("cloud-api.yandex.net", 443, (host,))
        targets.append(host)
        return SimpleNamespace(addresses=["203.0.113.10"], host=host)

    async def connect(address, port, **kwargs):
        assert (address, port) == ("203.0.113.10", 443)
        assert kwargs["server_hostname"] == "cloud-api.yandex.net"
        assert kwargs["ssl"].check_hostname
        response = json.dumps({"calendar_id": CALENDAR_ID, "name": NAME, "type": "USER"}).encode()
        reader = asyncio.StreamReader()
        reader.feed_data(
            b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(response)}\r\n\r\n".encode()
            + response
        )
        reader.feed_eof()
        return reader, SimpleNamespace(
            write=wires.append, drain=AsyncMock(), close=lambda: None, wait_closed=AsyncMock()
        )

    monkeypatch.setattr(transport, "acquire_outbound_target", acquire)
    monkeypatch.setattr(asyncio, "open_connection", connect)
    assert await create_calendar(TOKEN, f"  {NAME}  ") == CALENDAR_ID
    assert targets == ["cloud-api.yandex.net"]
    (wire,) = wires
    head, body = wire.split(b"\r\n\r\n", 1)
    request, *header_lines = head.split(b"\r\n")
    headers = httpx.Headers([line.split(b": ", 1) for line in header_lines])
    assert request == b"POST /v1/calendar/calendars HTTP/1.1"
    assert headers["Host"] == "cloud-api.yandex.net"
    assert {key: headers[key] for key in HEADERS} == HEADERS
    assert wire.count(TOKEN.encode()) == 1
    assert json.loads(body) == {"name": NAME}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,url,params,headers,body",
    [
        ("GET", URL, None, HEADERS, b'{"name":"Example"}'),
        ("POST", URL + "/", None, HEADERS, b'{"name":"Example"}'),
        ("POST", URL + "?x=1", None, HEADERS, b'{"name":"Example"}'),
        ("POST", URL, {"x": "1"}, HEADERS, b'{"name":"Example"}'),
        ("POST", URL.replace(".net/", ".net.evil.invalid/"), None, HEADERS, b'{"name":"Example"}'),
        ("POST", URL, None, {**HEADERS, "Host": "evil.invalid"}, b'{"name":"Example"}'),
        ("POST", URL, None, HEADERS, b'{"name":"Example","name":"Other"}'),
        ("POST", URL, None, HEADERS, b'{"name":"Example","owner":"Other"}'),
        ("POST", URL, None, HEADERS, b'{"name":"\\ud800"}'),
        ("POST", URL, None, HEADERS, b'{"name":42}'),
    ],
)
async def test_calendar_creation_rejects_other_wire_shapes(monkeypatch, method, url, params, headers, body):
    def acquire(*args, **kwargs):
        pytest.fail("A disallowed request reached outbound DNS")

    monkeypatch.setattr(transport, "acquire_outbound_target", acquire)
    with pytest.raises(CalendarError, match="^invalid_calendar_url$"):
        await transport.CalendarTransport().request(method, url, headers=headers, params=params, content=body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response,code",
    [
        *[(httpx.Response(status), "calendar_create_refused") for status in (400, 401, 403, 404, 409)],
        (httpx.Response(200, json={"calendar_id": CALENDAR_ID}), "calendar_create_uncertain"),
        (httpx.Response(201, json={"id": CALENDAR_ID}), "calendar_create_uncertain"),
        (httpx.Response(201, json={"calendar_id": "not-a-uuid"}), "calendar_create_uncertain"),
        (httpx.Response(201, json={"calendar_id": [CALENDAR_ID]}), "calendar_create_uncertain"),
        (httpx.Response(201, text=json.dumps({"calendar_id": CALENDAR_ID})), "calendar_create_uncertain"),
        (
            httpx.Response(201, headers={"Content-Type": "application/json"}, content=b'{"calendar_id":'),
            "calendar_create_uncertain",
        ),
        (
            httpx.Response(
                201,
                headers={"Content-Type": "application/json"},
                content=f'{{"calendar_id":"other","calendar_id":"{CALENDAR_ID}"}}'.encode(),
            ),
            "calendar_create_uncertain",
        ),
        (httpx.Response(500, json={"message": TOKEN}), "calendar_create_uncertain"),
        (httpx.Response(307, headers={"Location": "https://evil.invalid"}), "calendar_create_uncertain"),
        (httpx.ReadTimeout(TOKEN), "calendar_create_uncertain"),
        (CalendarError("calendar_redirect_forbidden"), "calendar_create_uncertain"),
    ],
)
async def test_post_results_are_sanitized_and_never_replayed(response, code):
    request = AsyncMock()
    if isinstance(response, BaseException):
        request.side_effect = response
    else:
        request.return_value = response
    with pytest.raises(CalendarError, match=f"^{code}$"):
        await create_calendar(TOKEN, NAME, transport=SimpleNamespace(request=request))
    request.assert_awaited_once()
