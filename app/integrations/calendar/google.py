"""Google Calendar wire adapter, conditional writes and complete incremental pages."""

import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

from app.integrations.calendar.transport import CalendarTransport
from app.services.calendar.contracts import CalendarError, EventInput, PreconditionFailed, ReauthRequired, WriteRefused


class GoogleCalendar:
    def __init__(self, token, calendar_id, *, transport=None):
        self.transport = transport or CalendarTransport()
        self.calendar_id = calendar_id
        self.headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
        self.base = "https://www.googleapis.com/calendar/v3/calendars/" + quote(calendar_id, safe="") + "/events"

    async def discover(self):
        """Only read accessible calendar names, keeping provider identifiers on the server."""
        params = {
            "fields": "nextPageToken,items(id,summary,summaryOverride,primary)",
            "minAccessRole": "reader",
            "maxResults": 250,
        }
        calendars = {}
        for _ in range(4):
            response = await self.transport.request(
                "GET",
                "https://www.googleapis.com/calendar/v3/users/me/calendarList",
                headers=self.headers,
                params=params,
            )
            if response.status_code != 200:
                raise CalendarError("google_calendar_unavailable")
            try:
                page = response.json()
            except ValueError:
                raise CalendarError("invalid_calendar_response") from None
            if (
                not isinstance(page, dict)
                or not isinstance(page.get("items", []), list)
                or len(page.get("items", [])) > 250
            ):
                raise CalendarError("invalid_calendar_response")
            for item in page.get("items", []):
                if not isinstance(item, dict):
                    raise CalendarError("invalid_calendar_response")
                key = "primary" if item.get("primary") is True else item.get("id")
                if not isinstance(key, str) or not key or len(key) > 500 or key in (".", ".."):
                    raise CalendarError("invalid_calendar_response")
                name = item.get("summaryOverride") or item.get("summary")
                name = name.strip() if isinstance(name, str) else ""
                calendars[key] = (name or "Без названия")[:100]
            token = page.get("nextPageToken")
            if not token:
                return tuple(sorted(calendars.items(), key=lambda entry: entry[0] != "primary"))
            if not isinstance(token, str) or len(token) > 4096:
                raise CalendarError("invalid_calendar_response")
            params["pageToken"] = token
        raise CalendarError("calendar_page_limit")

    async def verify_access(self, *, write: bool):
        """Check the account behind primary and the selected calendar, without fetching events."""
        response = await self.transport.request(
            "GET",
            "https://www.googleapis.com/calendar/v3/users/me/calendarList/primary",
            headers=self.headers,
            params={"fields": "id"},
        )
        if response.status_code != 200:
            raise CalendarError("google_calendar_unavailable")
        try:
            primary = response.json().get("id")
        except (ValueError, AttributeError):
            raise CalendarError("invalid_calendar_response") from None
        if not isinstance(primary, str) or not primary.strip():
            raise CalendarError("invalid_calendar_response")
        info = await self._request("GET", params={"fields": "accessRole,summary", "maxResults": 1})
        roles = {"writer", "owner"} if write else {"reader", "writer", "owner"}
        if info.get("accessRole") not in roles:
            raise CalendarError("calendar_access_denied")
        title = info.get("summary")
        label = title.strip() if isinstance(title, str) else ""
        return hashlib.sha256(primary.encode()).hexdigest(), (label or self.calendar_id)[:100]

    async def _request(self, method, suffix="", *, params=None, payload=None, etag=None):
        headers = dict(self.headers)
        if etag:
            headers["If-Match"] = etag
        if payload is not None:
            headers["Content-Type"] = "application/json"
        response = await self.transport.request(
            method,
            self.base + suffix,
            headers=headers,
            params=params,
            content=json.dumps(payload).encode() if payload is not None else None,
        )
        if response.status_code in {401, 403}:
            if method == "POST":
                raise WriteRefused()
            raise ReauthRequired()
        if response.status_code in {409, 412}:
            raise PreconditionFailed()
        if response.status_code == 410:
            raise CalendarError("sync_token_expired")
        if response.status_code == 404:
            raise CalendarError("event_missing")
        if response.status_code not in {200, 201, 204}:
            raise CalendarError()
        if response.status_code == 204:
            return None
        try:
            value = response.json()
            if not isinstance(value, dict):
                raise ValueError
            return value
        except ValueError:
            raise CalendarError("invalid_calendar_response") from None

    async def pull(self, cursor=None):
        """Stage every page before returning a cursor; 410 never deletes decisions."""
        params = {"showDeleted": "true", "singleEvents": "false", "maxResults": 2500}
        if cursor:
            params["syncToken"] = cursor
        items, seen = [], set()
        for _ in range(100):
            try:
                page = await self._request("GET", params=params)
            except CalendarError as exc:
                if exc.code == "sync_token_expired" and cursor:
                    return await self.pull(None)
                raise
            for item in page.get("items", []):
                if (
                    not isinstance(item, dict)
                    or not item.get("id")
                    or (not item.get("etag") and item.get("status") != "cancelled")
                ):
                    raise CalendarError("invalid_calendar_response")
                items.append(
                    {
                        "external_id": item["id"],
                        "etag": item.get("etag"),
                        "deleted": item.get("status") == "cancelled",
                        "payload": item,
                    }
                )
            token = page.get("nextPageToken")
            if not token:
                if not page.get("nextSyncToken"):
                    raise CalendarError("invalid_calendar_response")
                return items, page["nextSyncToken"]
            if token in seen:
                raise CalendarError("invalid_calendar_response")
            seen.add(token)
            params["pageToken"] = token
        raise CalendarError("calendar_page_limit")

    async def range_events(self, *, start, end, max_pages=3):
        """Bounded, read-only occurrence query independent of sync tokens."""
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

        def stamp(value):
            return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

        params = {
            "timeMin": stamp(start),
            "timeMax": stamp(end),
            "singleEvents": "true",
            "showDeleted": "false",
            "orderBy": "startTime",
            "maxResults": 100,
        }
        items, seen = [], set()
        for _ in range(max_pages):
            page = await self._request("GET", params=dict(params))
            values = page.get("items", [])
            if not isinstance(values, list) or len(values) > 100:
                raise CalendarError("invalid_calendar_response")
            for value in values:
                if not isinstance(value, dict):
                    raise CalendarError("invalid_calendar_response")
                if value.get("status") == "cancelled":
                    continue
                if not isinstance(value.get("start"), dict):
                    raise CalendarError("invalid_calendar_response")
                # Date-only needs the calendar's own verified timezone, not
                # an inferred UTC midnight. Fail the whole range rather than
                # claiming an incomplete month as successful.
                start_value = value["start"].get("dateTime")
                all_day = value["start"].get("date")
                title = value.get("summary") or "Событие"
                if all_day is not None and start_value is None and isinstance(title, str):
                    try:
                        if not isinstance(all_day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", all_day):
                            raise ValueError
                        date.fromisoformat(all_day)
                    except ValueError:
                        raise CalendarError("invalid_calendar_response") from None
                    # Civil dates belong to the calendar's own timezone, which
                    # this connection has not verified. Request the explicitly
                    # labelled inventory instead of hiding the entire source.
                    raise CalendarError("calendar_range_unavailable")
                if not isinstance(start_value, str) or not isinstance(title, str) or all_day is not None:
                    raise CalendarError("invalid_calendar_response")
                try:
                    if not re.fullmatch(
                        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", start_value
                    ):
                        raise ValueError
                    instant = datetime.fromisoformat(start_value.replace("Z", "+00:00"))
                    if instant.utcoffset() is None or instant >= end:
                        raise ValueError
                    if instant < start:
                        # Google timeMin filters by *end*, so an event which
                        # began earlier may validly overlap this month. This
                        # projection lists starts, not spanning day blocks.
                        bound = value.get("end")
                        ending = bound.get("dateTime") if isinstance(bound, dict) else None
                        if (
                            not isinstance(ending, str)
                            or bound.get("date") is not None
                            or not re.fullmatch(
                                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", ending
                            )
                        ):
                            raise ValueError
                        end_instant = datetime.fromisoformat(ending.replace("Z", "+00:00"))
                        if end_instant.utcoffset() is None or end_instant <= start or end_instant <= instant:
                            raise ValueError
                        continue
                except (ValueError, TypeError, OverflowError):
                    raise CalendarError("invalid_calendar_response") from None
                items.append({"title": title[:500], "when": start_value})
            token = page.get("nextPageToken")
            if not token:
                return {"items": items, "complete": True}
            if not isinstance(token, str) or token in seen:
                raise CalendarError("invalid_calendar_response")
            seen.add(token)
            params["pageToken"] = token
        return {"items": items, "complete": False}

    async def read(self, external_id):
        item = await self._request("GET", "/" + quote(external_id, safe=""))
        return {
            "external_id": item["id"],
            "etag": item.get("etag"),
            "deleted": item.get("status") == "cancelled",
            "payload": item,
        }

    @staticmethod
    def event_body(event: EventInput):
        def bound(value):
            return (
                {"dateTime": value.isoformat(), "timeZone": event.timezone}
                if isinstance(value, datetime)
                else {"date": value.isoformat()}
            )

        return {
            "summary": event.title,
            "description": event.description,
            "location": event.location,
            "start": bound(event.start),
            "end": bound(event.end),
            "recurrence": event.recurrence,
        }

    async def write(self, external_id, event, etag=None):
        body = self.event_body(event)
        if etag is None:
            body["id"] = external_id  # Deterministic provider id, never blind duplicate inserts.
            item = await self._request("POST", payload=body)
        else:
            item = await self._request("PATCH", "/" + quote(external_id, safe=""), payload=body, etag=etag)
        return {"external_id": item["id"], "etag": item.get("etag"), "deleted": False, "payload": item}

    async def delete(self, external_id, etag):
        if not etag:
            raise PreconditionFailed()
        await self._request("DELETE", "/" + quote(external_id, safe=""), etag=etag)
