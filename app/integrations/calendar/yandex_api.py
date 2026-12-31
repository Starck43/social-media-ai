"""Create a timed Yandex Calendar event once, after an approved task command has been claimed.

The REST API allocates the event ID. There is no client-specified ID, upsert or retry here.
"""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from app.integrations.calendar.transport import YANDEX_CALENDAR_API, YANDEX_REST_ID, CalendarTransport
from app.services.calendar.contracts import CalendarError, EventInput, ReauthRequired, WriteRefused

CREATE_SCOPE = "calendar:calendars.read calendar:events.read calendar:events.write"


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


def _response(response, expected):
    if response.status_code != expected:
        raise CalendarError("unexpected_calendar_response")
    try:
        data = json.loads(response.content, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise CalendarError("invalid_calendar_response") from None
    if not isinstance(data, dict):
        raise CalendarError("invalid_calendar_response")
    return data


def _bound(value, zone):
    if not isinstance(value, datetime) or value.microsecond or value.utcoffset() is None:
        raise CalendarError("unsupported_event_time")
    local = value.astimezone(zone)
    # No UTC offset is transmitted. Never guess which side of a clock change was intended.
    if local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset():
        raise CalendarError("ambiguous_event_time")
    return {"date_time": local.replace(tzinfo=None).isoformat(timespec="seconds"), "time_zone": zone.key}


class YandexEventCreator:
    """Only the REST create operation. The caller owns approval, dispatch claims and durable receipts."""

    def __init__(self, access_token: str, calendar_id: str, *, scope: str, transport=None):
        if (
            not isinstance(access_token, str)
            or not 1 <= len(access_token) <= 4096
            or any(not 33 <= ord(char) <= 126 for char in access_token)
            or not isinstance(scope, str)
            or set(scope.split()) != set(CREATE_SCOPE.split())
        ):
            raise ReauthRequired()
        if not isinstance(calendar_id, str) or not YANDEX_REST_ID.fullmatch(calendar_id) or calendar_id == access_token:
            raise CalendarError("invalid_calendar_id")
        self._token = access_token
        self._calendar_id = calendar_id
        self._transport = transport or CalendarTransport()
        self._prepared = None
        self._used = False

    async def _request(self, method, path, content=None):
        headers = {"Authorization": f"OAuth {self._token}", "Accept": "application/json"}
        if content is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = await self._transport.request(
                method, YANDEX_CALENDAR_API + path, headers=headers, content=content
            )
        except (OSError, TimeoutError, httpx.HTTPError):
            raise CalendarError() from None
        if response.status_code in (401, 403):
            if method == "POST":
                raise WriteRefused()
            raise ReauthRequired()
        return _response(response, 201 if method == "POST" else 200)

    async def create(self, event: EventInput):
        await self.prepare(event)
        return await self.dispatch()

    async def prepare(self, event: EventInput):
        """Check the exact destination before the task command is claimed."""
        if self._used:
            raise CalendarError("calendar_creator_consumed")
        self._used = True
        if event.description or event.location or event.recurrence:
            raise CalendarError("unsupported_task_event")
        zone = ZoneInfo(event.timezone)
        body = {
            "calendar_id": self._calendar_id,
            "summary": event.title,
            "start": _bound(event.start, zone),
            "end": _bound(event.end, zone),
        }
        calendar = await self._request("GET", "/user-calendars/" + self._calendar_id)
        capabilities = calendar.get("capabilities")
        if (
            calendar.get("calendar_id") != self._calendar_id
            or not isinstance(capabilities, dict)
            or capabilities.get("can_create_events") is not True
        ):
            raise CalendarError("calendar_not_writable")
        self._prepared = json.dumps(body).encode()

    async def dispatch(self):
        """Consume the preflighted payload exactly once, including on timeout or cancellation."""
        if self._prepared is None:
            raise CalendarError("calendar_creator_not_prepared")
        body, self._prepared = self._prepared, None
        result = await self._request("POST", "/events", body)
        # The documented 201 body has event_id but need not echo calendar_id.
        event_id = result.get("event_id")
        if (
            result.get("calendar_id", self._calendar_id) != self._calendar_id
            or not isinstance(event_id, str)
            or not YANDEX_REST_ID.fullmatch(event_id)
            or event_id == self._token
        ):
            raise CalendarError("invalid_calendar_receipt")
        return {"external_id": event_id, "etag": None}
