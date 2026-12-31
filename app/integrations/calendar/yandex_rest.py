"""Read-only Yandex 360 Calendar REST access, separate from manual CalDAV."""

import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from app.integrations.calendar.transport import (
    YANDEX_CALENDAR_API,
    YANDEX_ITERATION,
    YANDEX_RECURRENCE,
    YANDEX_REST_ID,
    CalendarTransport,
)
from app.services.calendar.contracts import CalendarError, ReauthRequired

_INVALID = "invalid_calendar_response"


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


def _bound(value):
    if not isinstance(value, dict):
        raise CalendarError(_INVALID)
    civil, local, zone = (value.get(key) for key in ("date", "date_time", "time_zone"))
    try:
        if civil is not None and local is None and zone is None and date.fromisoformat(civil).isoformat() == civil:
            return {"date": civil}
        if civil is not None or not isinstance(zone, str) or len(zone) > 100 or not YANDEX_RECURRENCE.fullmatch(local):
            raise ValueError
        instant = datetime.fromisoformat(local)
        if instant.tzinfo is not None:
            raise ValueError
        instant = instant.replace(tzinfo=ZoneInfo(zone))
        if instant.utcoffset() != instant.replace(fold=1).utcoffset():
            raise ValueError
        return {"dateTime": instant.isoformat(), "timeZone": zone}
    except (TypeError, ValueError, OverflowError, OSError, ZoneInfoNotFoundError):
        raise CalendarError(_INVALID) from None


def _stamp(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class YandexRestCalendar:
    def __init__(self, access_token, calendar_id=None, *, transport=None):
        if (
            not isinstance(access_token, str)
            or not 1 <= len(access_token) <= 4096
            or any(not 33 <= ord(char) <= 126 for char in access_token)
        ):
            raise ReauthRequired()
        self._token = access_token
        self._transport = transport or CalendarTransport()
        if calendar_id is not None and not self._valid_id(calendar_id):
            raise CalendarError("invalid_calendar_id")
        self._calendar_id = calendar_id

    def _valid_id(self, value):
        return isinstance(value, str) and YANDEX_REST_ID.fullmatch(value) and value != self._token

    async def _get(self, path, params=None):
        try:
            response = await self._transport.request(
                "GET",
                YANDEX_CALENDAR_API + path,
                headers={"Authorization": "OAuth " + self._token, "Accept": "application/json"},
                params=params,
            )
        except (OSError, TimeoutError, httpx.HTTPError):
            raise CalendarError() from None
        if response.status_code in (401, 403):
            raise ReauthRequired()
        if response.status_code == 404:
            raise CalendarError("event_missing" if path.startswith("/events/") else "calendar_unavailable")
        if response.status_code == 429:
            raise CalendarError("calendar_rate_limited")
        if response.status_code != 200:
            raise CalendarError()
        try:
            data = json.loads(response.content, object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            raise CalendarError(_INVALID) from None
        if not isinstance(data, dict):
            raise CalendarError(_INVALID)
        return data

    async def _pages(self, path, max_pages, **filters):
        seen = set()
        for _ in range(max_pages):
            page = await self._get(path, {"limit": 100, **filters})
            items = page.get("items")
            if not isinstance(items, list) or len(items) > 100 or not all(isinstance(x, dict) for x in items):
                raise CalendarError(_INVALID)
            if "iteration_key" not in page:
                yield items, True
                return
            key = page["iteration_key"]
            if not isinstance(key, str) or not YANDEX_ITERATION.fullmatch(key) or key in seen or self._token in key:
                raise CalendarError(_INVALID)
            seen.add(key)
            filters["iteration_key"] = key
            yield items, False

    def _text(self, value, limit):
        if not isinstance(value, str) or "\x00" in value or self._token in value:
            raise CalendarError(_INVALID)
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise CalendarError(_INVALID) from None
        return value[:limit]

    async def discover(self):
        calendars = {}
        async for items, complete in self._pages("/user-calendars", 10):
            for item in items:
                identity = item.get("calendar_id")
                label = self._text(item.get("name"), 500).strip()
                settings = item.get("user_settings", {})
                capabilities = item.get("capabilities", {})
                if (
                    not self._valid_id(identity)
                    or not label
                    or identity in calendars
                    or not isinstance(settings, dict)
                    or not isinstance(capabilities, dict)
                ):
                    raise CalendarError(_INVALID)
                # The API documents display order, not a guaranteed primary calendar.
                entry = {"id": identity, "label": label, "primary": item.get("is_primary") is True}
                if "can_create_events" in capabilities:
                    entry["can_create_events"] = capabilities["can_create_events"] is True
                order = settings.get("display_order")
                calendars[identity] = (order if type(order) is int else float("inf"), entry)
            if complete:
                ordered = sorted(calendars.values(), key=lambda pair: (not pair[1]["primary"], pair[0]))
                return [entry for _, entry in ordered]
        raise CalendarError("calendar_page_limit")

    def _event(self, item):
        identity = item.get("event_id")
        placements = item.get("calendars")
        if (
            not self._valid_id(identity)
            or not isinstance(placements, list)
            or not all(isinstance(p, dict) and self._valid_id(p.get("calendar_id")) for p in placements)
            or not any(p["calendar_id"] == self._calendar_id for p in placements)
        ):
            raise CalendarError(_INVALID)
        recurrence = item.get("recurrence_id")
        if recurrence is not None:
            if not isinstance(recurrence, str) or not YANDEX_RECURRENCE.fullmatch(recurrence):
                raise CalendarError(_INVALID)
            identity += "@" + recurrence
        start, end = _bound(item.get("start")), _bound(item.get("end"))
        if start.keys() != end.keys():
            raise CalendarError(_INVALID)
        if "date" in start:
            if end["date"] <= start["date"]:
                raise CalendarError(_INVALID)
        elif datetime.fromisoformat(end["dateTime"]) <= datetime.fromisoformat(start["dateTime"]):
            raise CalendarError(_INVALID)
        payload = {"start": start, "end": end}
        for field, limit in (("summary", 500), ("description", 20000), ("location", 1000)):
            if item.get(field) is not None:
                payload[field] = self._text(item[field], limit)
        # updated_at identifies observations only. It is not a conditional-write ETag.
        version = item.get("updated_at")
        if version is not None:
            version = self._text(version, 64)
        return {"external_id": identity, "etag": version, "deleted": False, "payload": payload}

    async def _events(self, start, end, max_pages):
        if self._calendar_id is None:
            raise CalendarError("invalid_calendar_id")
        # An inaccessible calendar could otherwise look like an empty filtered list.
        calendar = await self._get("/user-calendars/" + self._calendar_id)
        if calendar.get("calendar_id") != self._calendar_id:
            raise CalendarError(_INVALID)
        filters = {"from": _stamp(start), "to": _stamp(end), "calendar_ids": self._calendar_id, "time_zone": "UTC"}
        events = {}
        async for items, complete in self._pages("/events", max_pages, **filters):
            for item in items:
                event = self._event(item)
                if event["external_id"] in events:
                    raise CalendarError(_INVALID)
                events[event["external_id"]] = event
        return list(events.values()), complete

    async def pull(self, cursor=None):
        """The API lists occurrences, without a durable sync token or tombstones."""
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        events, complete = await self._events(today - timedelta(days=30), today + timedelta(days=90), 10)
        if not complete:
            raise CalendarError("calendar_page_limit")
        return events, None

    async def read(self, external_id):
        if self._calendar_id is None or not isinstance(external_id, str):
            raise CalendarError("invalid_calendar_id")
        identity, separator, recurrence = external_id.partition("@")
        if not self._valid_id(identity) or (separator and not YANDEX_RECURRENCE.fullmatch(recurrence)):
            raise CalendarError("invalid_event_id")
        params = {"recurrence_id": recurrence} if separator else None
        event = self._event(await self._get("/events/" + identity, params))
        if event["external_id"] != external_id:
            raise CalendarError(_INVALID)
        return event

    async def range_events(self, *, start, end, max_pages=3):
        if (
            not isinstance(start, datetime)
            or not isinstance(end, datetime)
            or start.utcoffset() is None
            or end.utcoffset() is None
            or not timedelta(0) < end - start <= timedelta(days=33)
            or type(max_pages) is not int
            or not 1 <= max_pages <= 3
        ):
            raise ValueError("invalid_calendar_range")
        events, complete = await self._events(start, end, max_pages)
        items = []
        for event in events:
            payload = event["payload"]
            if "date" in payload["start"]:
                # A civil date has no verified calendar-zone offset. Use the inventory.
                raise CalendarError("calendar_range_unavailable")
            when = payload["start"]["dateTime"]
            instant = datetime.fromisoformat(when)
            if instant >= end or datetime.fromisoformat(payload["end"]["dateTime"]) <= start:
                raise CalendarError(_INVALID)
            if instant >= start:
                items.append({"id": event["external_id"], "title": payload.get("summary") or "Событие", "when": when})
        return {"items": items, "complete": complete}
