"""One-shot Yandex Calendar changes. No connection selection, approval, persistence or automatic replay."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from app.integrations.calendar.transport import MAX_BODY, YANDEX_CALENDAR_API, YANDEX_REST_ID, CalendarTransport
from app.integrations.calendar.yandex_api import CREATE_SCOPE
from app.integrations.calendar.yandex_rest import YandexRestCalendar, _unique_object
from app.services.calendar.contracts import CalendarError, PreconditionFailed, ReauthRequired

_LOCAL = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}")
_STAMP = re.compile(_LOCAL.pattern + r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")
_ZONE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)*")
_REVISION = re.compile(r"[0-9a-f]{64}")
_PATCH_LIMIT = 8192
_INVALID = "invalid_calendar_response"


def _reject_constant(value: str):
    raise ValueError(_INVALID)


@dataclass(frozen=True, slots=True, repr=False)
class EventSnapshot:
    """Safe fields for a preview, plus a version for this exact calendar and receipt event.

    Each bound is (local ISO time to seconds, IANA zone). Persist revision with the
    preview; never rebuild it from a subsequent read after the user confirms.
    """

    revision: str
    title: str
    start: tuple[str, str]
    end: tuple[str, str]


@dataclass(frozen=True, slots=True)
class ChangeResult:
    status: Literal["confirmed", "rejected", "conflict", "uncertain"]
    code: str
    # True means handed to the transport, not proof that bytes reached the server.
    dispatched: bool


def _valid_text(text, maximum):
    return (
        isinstance(text, str)
        and 0 < len(text) <= maximum
        and bool(text.strip())
        and not any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in text)
    )


def _instant(bound):
    if not isinstance(bound, dict) or bound.keys() != {"date_time", "time_zone"}:
        raise ValueError
    local, zone = bound["date_time"], bound["time_zone"]
    if (
        not isinstance(local, str)
        or not _LOCAL.fullmatch(local)
        or not isinstance(zone, str)
        or len(zone) > 100
        or not _ZONE_NAME.fullmatch(zone)
        or zone in {"localtime", "posixrules"}
        or zone.startswith(("posix/", "right/"))
    ):
        raise ValueError
    try:
        civil = datetime.fromisoformat(local).replace(tzinfo=ZoneInfo(zone))
        # Offset-less wire times cannot distinguish a repeated hour or represent a skipped one.
        if civil.utcoffset() == civil.replace(fold=1).utcoffset():
            return civil.astimezone(timezone.utc)
    except (OSError, OverflowError, ZoneInfoNotFoundError):
        pass
    raise ValueError


def _stamp(value):
    if not isinstance(value, str) or not _STAMP.fullmatch(value):
        raise ValueError
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def _validate_patch(value, token):
    if not isinstance(value, dict) or not value or value.keys() - {"summary", "start", "end"}:
        raise ValueError
    if "summary" in value and (not _valid_text(value["summary"], 500) or token in value["summary"]):
        raise ValueError
    for field in ("start", "end"):
        if field in value:
            _instant(value[field])
    if "start" in value and "end" in value and _instant(value["end"]) <= _instant(value["start"]):
        raise ValueError


def permits_change_wire(method, headers, content):
    """Extra allowlist for the three T36 targets in CalendarTransport, not an authorization decision."""
    fields = {"Authorization", "Accept", "Content-Type"} if method == "PATCH" else {"Authorization", "Accept"}
    if (
        not isinstance(headers, dict)
        or headers.keys() != fields
        or headers["Accept"] != "application/json"
        or not isinstance(headers["Authorization"], str)
        or not headers["Authorization"].startswith("OAuth ")
    ):
        return False
    token = headers["Authorization"][6:]
    if not 1 <= len(token) <= 4096 or any(not 33 <= ord(ch) <= 126 for ch in token):
        return False
    if method in ("GET", "DELETE"):
        return content is None
    if (
        method != "PATCH"
        or headers["Content-Type"] != "application/json"
        or not isinstance(content, bytes)
        or not 0 < len(content) <= _PATCH_LIMIT
    ):
        return False
    try:
        _validate_patch(json.loads(content.decode("utf-8"), object_pairs_hook=_unique_object), token)
    except (ValueError, OverflowError, RecursionError):
        return False
    return True


class YandexEventChanges:
    """Bind one instance to the verified grant, selected calendar and app-created receipt ID."""

    def __init__(self, access_token: str, calendar_id: str, event_id: str, *, scope: str, transport=None):
        if not isinstance(scope, str) or set(scope.split()) != set(CREATE_SCOPE.split()):
            raise ReauthRequired()
        self._transport = transport if transport is not None else CalendarTransport()
        self._reader = YandexRestCalendar(access_token, calendar_id, transport=self._transport)
        if not isinstance(calendar_id, str) or not YANDEX_REST_ID.fullmatch(calendar_id):
            raise CalendarError("invalid_calendar_id")
        if not self._reader._valid_id(event_id) or event_id == calendar_id:
            raise CalendarError("invalid_event_id")
        self._token = access_token
        self._calendar_id = calendar_id
        self._event_id = event_id
        self._path = "/events/" + event_id
        self._started = False
        self._intent = None

    def _validate_event(self, event, *, placement_required):
        """PATCH doesn't return calendars by contract; GET must prove a single visible placement."""
        if (
            not isinstance(event, dict)
            or event.get("event_id") != self._event_id
            or event.get("relation_type") != "ORGANIZER"
            or "repetition" in event
            or "recurrence_id" in event
            or event.get("calendar_id", self._calendar_id) != self._calendar_id
            or (
                (placement_required or "calendars" in event)
                and event.get("calendars") != [{"calendar_id": self._calendar_id}]
            )
            or ("ical_uid" in event and not _valid_text(event["ical_uid"], 1024))
            or not _valid_text(event.get("organizer"), 320)
            or not re.fullmatch(r"[^\s@]+@[^\s@]+", event["organizer"])
            or not _valid_text(event.get("summary"), 500)
            or self._token in event["summary"]
        ):
            raise ValueError
        seq = event.get("sequence", 0)
        if type(seq) is not int or seq < 0 or _instant(event["end"]) <= _instant(event["start"]):
            raise ValueError
        _stamp(event.get("updated_at"))

    async def _observe(self):
        cal = await self._reader._get("/user-calendars/" + self._calendar_id)
        caps = cal.get("capabilities")
        if (
            cal.get("calendar_id") != self._calendar_id
            or not isinstance(caps, dict)
            or caps.get("can_edit_events") is not True
        ):
            raise CalendarError("calendar_not_writable")
        # No decisions filter: declining/tentative guests are still guests. Never infer
        # emptiness from an empty first page with a continuation or from get-event alone.
        guests = await self._reader._get(self._path + "/participants")
        if (
            guests.keys() - {"items", "limit"}
            or guests.get("items") != []
            or type(guests.get("limit", 10)) is not int
            or not 0 <= guests.get("limit", 10) <= 100
        ):
            raise CalendarError("calendar_guests_not_excluded")
        event = await self._reader._get(self._path)
        try:
            self._validate_event(event, placement_required=True)
            canonical = json.dumps([self._calendar_id, event], sort_keys=True, separators=(",", ":"), allow_nan=False)
            revision = hashlib.sha256(canonical.encode("ascii")).hexdigest()
        except (KeyError, ValueError, OverflowError, RecursionError):
            raise CalendarError(_INVALID) from None
        return event, revision

    async def snapshot(self) -> EventSnapshot:
        raw, revision = await self._observe()
        start, end = ((raw[k]["date_time"], raw[k]["time_zone"]) for k in ("start", "end"))
        return EventSnapshot(revision, raw["summary"], start, end)

    async def _fresh(self, expected, patch):
        raw, revision = await self._observe()
        if revision != expected:
            raise PreconditionFailed()
        if patch is not None:
            if all(raw[k] == v for k, v in patch.items()):
                raise CalendarError("calendar_change_noop")
            if _instant(patch.get("end", raw["end"])) <= _instant(patch.get("start", raw["start"])):
                raise CalendarError("invalid_event_bounds")
        return raw

    async def prepare(self, operation, *, expected: str, changes=None):
        """Validate a frozen preview, without writing. Check again at dispatch after the durable claim."""
        if self._started:
            raise CalendarError("calendar_change_consumed")
        self._started = True
        if not isinstance(expected, str) or not _REVISION.fullmatch(expected):
            raise CalendarError("invalid_expected_snapshot")
        if operation == "delete" and changes is None:
            body = patch = None
        elif operation == "patch":
            try:
                _validate_patch(changes, self._token)
                body = json.dumps(changes, separators=(",", ":"), allow_nan=False).encode("ascii")
                if len(body) > _PATCH_LIMIT:
                    raise ValueError
                patch = json.loads(body)
            except (ValueError, TypeError, OverflowError, RecursionError):
                raise CalendarError("invalid_event_patch") from None
        else:
            raise CalendarError("unsupported_event_change")
        await self._fresh(expected, patch)
        self._intent = (operation.upper(), expected, body)

    def _patch_confirmed(self, response, before, patch):
        media_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        if response.status_code != 200 or media_type != "application/json" or not 0 < len(response.content) <= MAX_BODY:
            return False
        try:
            updated = json.loads(
                response.content.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant
            )
            self._validate_event(updated, placement_required=False)
            return (
                all(
                    before.get(k) == updated.get(k)
                    for k in ("organizer", "ical_uid", "created_at", "description", "location", "conference", "rules")
                )
                and ("sequence" not in before or updated.get("sequence", -1) >= before["sequence"])
                and _stamp(updated["updated_at"]) >= _stamp(before["updated_at"])
                and all(updated[k] == patch.get(k, before[k]) for k in ("summary", "start", "end"))
            )
        except (KeyError, ValueError, OverflowError, RecursionError):
            return False

    async def dispatch(self) -> ChangeResult:
        """At most one mutation on this instance, even on concurrent use, timeout or cancellation."""
        intent, self._intent = self._intent, None
        if intent is None:
            raise CalendarError("calendar_change_not_prepared")
        method, expected, body = intent
        patch = json.loads(body) if body is not None else None
        try:
            before = await self._fresh(expected, patch)
        except CalendarError as exc:
            if isinstance(exc, PreconditionFailed) or exc.code == "event_missing":
                return ChangeResult("conflict", "target_changed_or_missing", False)
            return ChangeResult("rejected", "preflight_failed", False)
        headers = {"Authorization": "OAuth " + self._token, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = await self._transport.request(
                method, YANDEX_CALENDAR_API + self._path, headers=headers, content=body
            )
        except (CalendarError, OSError, httpx.HTTPError):
            return ChangeResult("uncertain", "unverified_delivery", True)
        status = response.status_code
        if status in (404, 409):
            return ChangeResult("conflict", "target_changed_or_missing", True)
        if status in (400, 401, 403, 429):
            return ChangeResult(
                "rejected", {400: "bad_request", 401: "reauth", 403: "forbidden", 429: "rate_limited"}[status], True
            )
        if method == "PATCH":
            confirmed = self._patch_confirmed(response, before, patch)
        else:
            confirmed = (
                status == 204
                and response.content == b""
                and "transfer-encoding" not in response.headers
                and response.headers.get("content-length", "0") == "0"
            )
        return (
            ChangeResult("confirmed", "applied", True)
            if confirmed
            else ChangeResult("uncertain", "unverified_receipt", True)
        )
