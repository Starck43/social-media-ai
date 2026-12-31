"""Receipt-bound Yandex changes; every credential, response and socket here is synthetic."""

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.integrations.calendar import transport
from app.services.calendar.contracts import CalendarError

API = "https://cloud-api.yandex.net/v1/calendar"
C = "019eb15f-5bb9-7a98-b605-e9a81961f7c4"
E = "123e4567-e89b-12d3-a456-426655440000"
O = "11111111-2222-3333-4444-555555555555"
TOKEN = "synthetic-test-grant"
SCOPE = "calendar:calendars.read calendar:events.read calendar:events.write"
CAL = {"calendar_id": C, "capabilities": {"can_edit_events": True}}
GUESTS = {"items": [], "limit": 10}
AUTH = {"Authorization": "OAuth " + TOKEN, "Accept": "application/json"}


def bound(time, zone="Europe/Moscow"):
    return {"date_time": time, "time_zone": zone}


EVENT = {
    "event_id": E,
    "ical_uid": "example-only@test.invalid",
    "calendars": [{"calendar_id": C}],
    "relation_type": "ORGANIZER",
    "organizer": "owner@example.invalid",
    "sequence": 1,
    "updated_at": "2026-09-28T08:00:00Z",
    "summary": "Synthetic appointment",
    "start": bound("2026-10-03T09:00:00"),
    "end": bound("2026-10-03T10:00:00"),
    "description": "Unrelated private description",
    "location": "Unrelated private location",
}
PATCH = {"summary": "Changed title", "end": bound("2026-10-03T11:15:00")}


def adapter(network=None, **overrides):
    from app.integrations.calendar.yandex_event_changes import YandexEventChanges

    args = {"access_token": TOKEN, "calendar_id": C, "event_id": E, "scope": SCOPE, "transport": network}
    return YandexEventChanges(**{**args, **overrides})


class Network:
    """Stub the provider, not its SDK. Reject any unexpected method, target, header or query."""

    def __init__(self):
        self.cal = copy.deepcopy(CAL)
        self.event = copy.deepcopy(EVENT)
        self.guests = copy.deepcopy(GUESTS)
        self.writes = []
        self.reads = []
        self.answer = None
        self.read_answer = None

    async def request(self, method, url, *, headers, content=None, params=None):
        assert params is None and url.startswith(API + "/")
        if method == "GET":
            assert headers == AUTH and content is None
            self.reads.append(url)
            result = {
                API + "/user-calendars/" + C: self.cal,
                API + "/events/" + E: self.event,
                API + "/events/" + E + "/participants": self.guests,
            }[url]
            return self.read_answer or httpx.Response(200, json=result)
        assert url == API + "/events/" + E and method in ("PATCH", "DELETE")
        assert headers == ({**AUTH, "Content-Type": "application/json"} if method == "PATCH" else AUTH)
        self.writes.append((method, content))
        if isinstance(self.answer, BaseException):
            raise self.answer
        if self.answer is not None:
            return self.answer
        if method == "DELETE":
            assert content is None
            return httpx.Response(204)
        assert isinstance(content, bytes)
        # The documented PATCH reply includes event_id, not necessarily calendars.
        reply = {**self.event, **json.loads(content), "sequence": 2, "updated_at": "2026-10-01T09:23:30Z"}
        reply.pop("calendars")
        return httpx.Response(200, json=reply)


async def prepared(net, op="patch", changes=PATCH):
    client = adapter(net)
    snap = await client.snapshot()
    assert snap.title == EVENT["summary"] and len(snap.revision) == 64
    await client.prepare(op, expected=snap.revision, changes=changes if op == "patch" else None)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("op,extra", [("patch", b""), ("delete", b""), ("delete", b"unexpected")])
async def test_public_flow_through_pinned_https(monkeypatch, op, extra):
    provider = Network()
    wires = []
    verify_target = []

    def acquire(host, port, *, policy):
        assert (host, port, policy.allowed_hosts) == ("cloud-api.yandex.net", 443, (host,))
        return SimpleNamespace(addresses=["203.0.113.10"], host=host)

    async def connect(address, port, **kw):
        assert (address, port) == ("203.0.113.10", 443)
        assert kw["server_hostname"] == "cloud-api.yandex.net" and kw["ssl"].check_hostname
        reader = asyncio.StreamReader()

        async def drain():
            wire = wires[-1]
            head, body = wire.split(b"\r\n\r\n", 1)
            assert b"Host: cloud-api.yandex.net\r\n" in head and b"If-Match:" not in head
            assert wire.count(TOKEN.encode()) == 1
            method, path, _ = head.split(b"\r\n", 1)[0].decode().split()
            assert "?" not in path
            sent_headers = httpx.Headers([line.split(b": ", 1) for line in head.split(b"\r\n")[1:]])
            assert sent_headers["Authorization"] == AUTH["Authorization"]
            assert sent_headers["Accept"] == "application/json"
            assert (sent_headers.get("Content-Type") == "application/json") == (method == "PATCH")
            verify_target.append((method, path))
            reply = await provider.request(
                method,
                "https://cloud-api.yandex.net" + path,
                headers={**AUTH, **({"Content-Type": "application/json"} if method == "PATCH" else {})},
                content=body or None,
            )
            reader.feed_data(
                f"HTTP/1.1 {reply.status_code} OK\r\n".encode()
                + (b"Content-Type: application/json\r\n" if reply.content else b"")
                + f"Content-Length: {len(reply.content)}\r\n\r\n".encode()
                + reply.content
                + (extra if method == "DELETE" else b"")
            )
            reader.feed_eof()

        return reader, SimpleNamespace(write=wires.append, drain=drain, close=lambda: None, wait_closed=AsyncMock())

    monkeypatch.setattr(transport, "acquire_outbound_target", acquire)
    monkeypatch.setattr(asyncio, "open_connection", connect)
    client = await prepared(None, op)
    result = await client.dispatch()
    assert (result.status, result.dispatched) == ("uncertain" if extra else "confirmed", True)
    assert verify_target[-1] == (op.upper(), "/v1/calendar/events/" + E)
    assert len(provider.writes) == 1 and (
        json.loads(provider.writes[0][1]) if op == "patch" else provider.writes[0][1]
    ) == (PATCH if op == "patch" else None)
    # Three separate preflights: preview, preparation and immediate dispatch recheck.
    for section in range(0, 9, 3):
        assert set(provider.reads[section : section + 3]) == {
            API + "/events/" + E,
            API + "/events/" + E + "/participants",
            API + "/user-calendars/" + C,
        }
    with pytest.raises(CalendarError):
        await client.dispatch()
    assert len(wires) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"calendar_id": "primary"},
        {"event_id": E + "@2026-10-03T09:00:00"},
        {"event_id": "../" + E},
        {"event_id": TOKEN},
        {"access_token": E},
        {"access_token": ""},
        {"scope": "calendar:read_all"},
        {"scope": SCOPE + " calendar:write_all"},
        {"access_token": "bad\nheader"},
    ],
)
async def test_constructor_rejects_unbound_ids_and_unverified_grant_shape(overrides):
    net = Network()
    with pytest.raises(CalendarError):
        await adapter(net, **overrides).snapshot()
    assert net.reads == net.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,bad",
    [
        ("cal", {"calendar_id": O, "capabilities": {"can_edit_events": True}}),
        ("cal", {"calendar_id": C, "capabilities": {"can_create_events": True}}),
        ("cal", {"calendar_id": C, "capabilities": {"can_edit_events": 1}}),
        ("event", {"event_id": O}),
        ("event", {"calendars": []}),
        ("event", {"calendars": [{"calendar_id": O}]}),
        ("event", {"calendars": [{"calendar_id": C}, {"calendar_id": O}]}),
        ("event", {"calendars": [{"calendar_id": C}, {"calendar_id": C}]}),
        ("event", {"relation_type": "ATTENDEE"}),
        ("event", {"organizer": ""}),
        ("event", {"updated_at": "2026-02-30T00:00:00Z"}),
        ("event", {"updated_at": None}),
        ("event", {"updated_at": "2026-10-03T10:00:00+01:70"}),
        ("event", {"ical_uid": []}),
        ("event", {"repetition": {"freq": "WEEKLY"}}),
        ("event", {"recurrence_id": "2026-10-03T09:00:00"}),
        ("event", {"repetition": None}),
        ("event", {"start": {"date": "2026-10-03"}}),
        ("event", {"end": bound("2026-10-03T08:00:00")}),
        ("guests", {"items": [{"email": "guest@example.invalid", "decision": "DECLINED"}]}),
        ("guests", {"items": [], "iteration_key": "next"}),
        ("guests", {"items": [], "iteration_key": None}),
        ("guests", {}),
        ("guests", {"items": None}),
    ],
)
async def test_unsafe_or_unproven_evidence_never_writes(key, bad):
    net = Network()
    setattr(net, key, {**net.event, **bad} if key == "event" else bad)
    with pytest.raises(CalendarError):
        await adapter(net).snapshot()
    assert not net.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"summary": ""},
        {"summary": "a" * 501},
        {"summary": "secret:" + TOKEN},
        {"participants": []},
        {"organizer": "other@example.invalid"},
        {"calendar_id": O},
        {"recurrence_id": "x"},
        {"start": {"date": "2026-10-03"}},
        {"end": bound("2026-02-30T12:00:00")},
        {"end": bound("2026-10-03T06:15:00")},
        {"end": bound("2026-10-03T10:15:00Z")},
        {"end": bound("2026-10-03T11:15:00", "Etc/Not_A_Zone")},
        {"end": bound("2026-10-25T02:15:00", "Europe/Berlin")},
        {"end": bound("2026-03-29T02:15:00", "Europe/Berlin")},
        {"summary": EVENT["summary"]},
    ],
)
async def test_unapproved_or_unrepresentable_patch_never_writes(bad):
    net = Network()
    with pytest.raises(CalendarError):
        await prepared(net, changes=bad)
    assert not net.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["delete", "patch"])
@pytest.mark.parametrize(
    "what", ["title", "version", "organizer", "location", "moved", "invited", "write_revoked", "404"]
)
async def test_changes_after_preparation_are_not_dispatched(op, what):
    net = Network()
    client = await prepared(net, op)
    if what == "invited":
        net.guests["items"] = [{"email": "guest@example.invalid"}]
    elif what == "write_revoked":
        net.cal["capabilities"]["can_edit_events"] = False
    elif what == "404":
        net.read_answer = httpx.Response(404)
    else:
        net.event.update(
            {
                "title": {"summary": "External edit"},
                "version": {"sequence": 2},
                "organizer": {"organizer": "other@example.invalid"},
                "location": {"location": "moved desk"},
                "moved": {"calendars": [{"calendar_id": O}]},
            }[what]
        )
    outcome = await client.dispatch()
    assert outcome.status in {"conflict", "rejected"} and outcome.dispatched is False and not net.writes
    with pytest.raises(CalendarError):
        await client.dispatch()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "op,status,expected",
    [
        ("delete", 404, "conflict"),
        ("patch", 409, "conflict"),
        ("delete", 403, "rejected"),
        ("patch", 401, "rejected"),
        ("delete", 429, "rejected"),
        ("patch", 400, "rejected"),
        ("delete", 500, "uncertain"),
        ("patch", 302, "uncertain"),
        ("delete", 200, "uncertain"),
        ("patch", 204, "uncertain"),
        ("patch", 408, "uncertain"),
    ],
)
async def test_write_status_without_blind_retry(op, status, expected):
    net = Network()
    client = await prepared(net, op)
    net.answer = httpx.Response(status, text="private error " + TOKEN)
    result = await client.dispatch()
    assert (result.status, result.dispatched) == (expected, True) and len(net.writes) == 1
    assert "private" not in repr(result) and TOKEN not in repr(result)
    with pytest.raises(CalendarError):
        await client.dispatch()
    assert len(net.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "op,answer",
    [
        ("delete", TimeoutError(TOKEN)),
        ("patch", httpx.ReadTimeout(TOKEN)),
        *[
            (
                "patch",
                httpx.Response(
                    200,
                    content=(json.dumps({**EVENT, **PATCH})[:-1] + ',"extra":' + literal + "}").encode(),
                    headers={"Content-Type": "application/json"},
                ),
            )
            for literal in ("NaN", "Infinity", "-Infinity")
        ],
        ("delete", httpx.Response(204, content=b"x")),
        ("delete", httpx.Response(204, headers={"Content-Length": "9"})),
        ("patch", httpx.Response(200, content=b"{")),
        ("patch", httpx.Response(200, json={"event_id": E})),
        ("patch", httpx.Response(200, json={**EVENT, **PATCH, "event_id": O})),
        ("patch", httpx.Response(200, json={**EVENT, **PATCH, "calendars": [{"calendar_id": O}]})),
        ("patch", httpx.Response(200, json={**EVENT, **PATCH, "organizer": "another@example.invalid"})),
        ("patch", httpx.Response(200, json={**EVENT, **PATCH, "summary": "wrong echo"})),
        ("patch", httpx.Response(200, json={**EVENT, **PATCH, "description": "outside edit"})),
        ("patch", httpx.Response(200, json={**EVENT, **PATCH}, headers={"Content-Type": "text/html"})),
        (
            "patch",
            httpx.Response(200, content=(json.dumps({**EVENT, **PATCH})[:-1] + ',"summary":"duplicate"}').encode()),
        ),
    ],
)
async def test_unproven_receipt_is_uncertain_not_success(op, answer):
    net = Network()
    client = await prepared(net, op)
    net.answer = answer
    result = await client.dispatch()
    assert result.status == "uncertain" and result.dispatched and len(net.writes) == 1
    assert TOKEN not in repr(result) and "private" not in repr(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_single_use_during_blocked_write_and_after_cancellation(cancel):
    entered, release = asyncio.Event(), asyncio.Event()

    class PausedNetwork(Network):
        async def request(self, method, url, **kwargs):
            response = await super().request(method, url, **kwargs)
            if method == "PATCH":
                entered.set()
                await release.wait()
            return response

    net = PausedNetwork()
    changes = {"summary": "Confirmed draft"}
    client = await prepared(net, changes=changes)
    changes["summary"] = "Unapproved replacement"
    in_flight = asyncio.create_task(client.dispatch())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(CalendarError):
            await client.dispatch()
        if cancel:
            in_flight.cancel()
            with pytest.raises(asyncio.CancelledError):
                await in_flight
        else:
            release.set()
            assert (await in_flight).status == "confirmed"
        with pytest.raises(CalendarError):
            await client.dispatch()
    finally:
        release.set()
        await asyncio.gather(in_flight, return_exceptions=True)
    assert [json.loads(body) for _, body in net.writes] == [{"summary": "Confirmed draft"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"summary": "Title only"},
        {"start": bound("2026-10-03T06:00:01", "UTC")},
        {"start": bound("2026-10-04T10:15:00", "UTC"), "end": bound("2026-10-04T13:45:00", "Europe/Moscow")},
    ],
)
async def test_partial_changes_send_only_confirmed_keys(changes):
    net = Network()
    client = await prepared(net, changes=changes)
    assert (await client.dispatch()).status == "confirmed"
    assert [json.loads(body) for _, body in net.writes] == [changes]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", [httpx.Response(429, text=TOKEN), httpx.Response(200, content=b"{"), TimeoutError(TOKEN)]
)
async def test_read_failure_at_point_of_dispatch_never_attempts_mutation(bad):
    net = Network()
    client = await prepared(net)
    original = net.request

    async def at_read(method, url, **kwargs):
        if method == "GET" and url.endswith("/participants"):
            if isinstance(bad, BaseException):
                raise bad
            return bad
        return await original(method, url, **kwargs)

    net.request = at_read
    outcome = await client.dispatch()
    assert (outcome.status, outcome.dispatched) == ("rejected", False)
    assert TOKEN not in repr(outcome) and not net.writes


@pytest.mark.asyncio
async def test_missing_or_wrong_confirmation_never_dispatches():
    net = Network()
    for op, expected, changes in [
        ("patch", "0" * 64, PATCH),
        ("patch", "", PATCH),
        ("upsert", "0" * 64, PATCH),
        ("delete", "0" * 64, PATCH),
    ]:
        client = adapter(net)
        with pytest.raises(CalendarError):
            await client.prepare(op, expected=expected, changes=changes)
        with pytest.raises(CalendarError):
            await client.dispatch()
    assert not net.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,url,params,content,extra",
    [
        ("PATCH", API + "/events/" + E, None, b"{}", {}),
        ("PATCH", API + "/events/" + E, None, b'{"calendar_id":"x"}', {}),
        ("PATCH", API + "/events/" + E, None, b'{"summary":"a","summary":"b"}', {}),
        ("PATCH", API + "/events/" + E, None, b'{"start":{"date":"2026-10-03"}}', {}),
        ("PATCH", API + "/events/" + E, None, b'{"end":{"date_time":"2026-02-30T10:00:00","time_zone":"UTC"}}', {}),
        ("PATCH", API + "/events/" + E, {"recurrence_id": "2026-10-03T09:00:00"}, b'{"summary":"x"}', {}),
        ("PATCH", API + "/events/" + E, None, b'{"summary":"x"}', {"If-Match": "invented-token"}),
        ("DELETE", API + "/events/" + E, None, None, {"Host": "other.invalid"}),
        ("DELETE", API + "/events/" + E, None, b"", {}),
        ("DELETE", API + "/events/" + E + "?x=1", None, None, {}),
        ("DELETE", API + "/events/" + E, {}, None, {}),
        ("DELETE", API + "/events/" + E + "/participants", None, None, {}),
        ("DELETE", API + "/events/" + E.upper(), None, None, {}),
        ("DELETE", API + "/events/" + E + "/../" + O, None, None, {}),
        ("DELETE", API + "/events/" + E + "%2Fparticipants", None, None, {}),
        (
            "DELETE",
            API.replace("cloud-api.yandex.net", "cloud-api.yandex.net.other.invalid") + "/events/" + E,
            None,
            None,
            {},
        ),
        ("GET", API + "/events/" + E + "/participants", {"decisions": "ACCEPTED"}, None, {}),
        ("GET", API + "/events/" + E + "/participants", None, b"", {}),
        ("GET", API + "/events/" + E + "/participants/me", None, None, {}),
        ("POST", API + "/events/" + E, None, b'{"summary":"x"}', {}),
    ],
)
async def test_pinned_transport_does_not_widen_method_path_body_or_headers(
    monkeypatch, method, url, params, content, extra
):
    monkeypatch.setattr(transport, "acquire_outbound_target", lambda *_a, **_k: pytest.fail("unexpected egress"))
    headers = {**AUTH, **({"Content-Type": "application/json"} if method == "PATCH" else {}), **extra}
    with pytest.raises(CalendarError):
        await transport.CalendarTransport().request(method, url, params=params, content=content, headers=headers)
