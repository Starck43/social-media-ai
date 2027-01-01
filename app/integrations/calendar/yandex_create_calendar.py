"""Explicit, one-shot Yandex 360 calendar creation."""

import json
import unicodedata

import httpx

from app.integrations.calendar.transport import YANDEX_CALENDAR_CREATE, YANDEX_REST_ID, CalendarTransport
from app.services.calendar.contracts import CalendarError

MAX_NAME_LENGTH = 500
_REFUSED = "calendar_create_refused"
_UNCERTAIN = "calendar_create_uncertain"


def validate_name(name: str) -> str:
    if not isinstance(name, str):
        raise CalendarError("calendar_name_invalid")
    clean = name.strip()
    if not 1 <= len(clean) <= MAX_NAME_LENGTH or any(unicodedata.category(char) in {"Cc", "Cs"} for char in name):
        raise CalendarError("calendar_name_invalid")
    return clean


def _valid_token(token):
    return isinstance(token, str) and 1 <= len(token) <= 4096 and all(33 <= ord(char) <= 126 for char in token)


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


def _reject_constant(_value):
    raise ValueError


def _load_json(content):
    return json.loads(content.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant)


def permits_create_wire(headers, content):
    """Allow exactly the documented request shape at the transport boundary."""
    if (
        not isinstance(headers, dict)
        or headers.keys() != {"Accept", "Authorization", "Content-Type"}
        or headers["Accept"] != "application/json"
        or headers["Content-Type"] != "application/json"
        or not isinstance(headers["Authorization"], str)
        or not headers["Authorization"].startswith("OAuth ")
        or not isinstance(content, bytes)
        or not 0 < len(content) <= 8192
    ):
        return False
    token = headers["Authorization"][6:]
    if not _valid_token(token):
        return False
    try:
        body = _load_json(content)
        if not isinstance(body, dict) or body.keys() != {"name"}:
            return False
        name = body["name"]
        return validate_name(name) == name and token not in name
    except (CalendarError, ValueError, RecursionError):
        return False


async def create_calendar(access_token: str, name: str, *, transport=None) -> str:
    """Return the new ID only after a documented confirmation of the single POST."""
    name = validate_name(name)
    if not _valid_token(access_token) or access_token in name:
        raise CalendarError(_REFUSED)
    client = CalendarTransport() if transport is None else transport
    try:
        response = await client.request(
            "POST",
            YANDEX_CALENDAR_CREATE,
            headers={
                "Accept": "application/json",
                "Authorization": "OAuth " + access_token,
                "Content-Type": "application/json",
            },
            content=json.dumps({"name": name}, ensure_ascii=False).encode("utf-8"),
        )
    except (CalendarError, OSError, TimeoutError, httpx.HTTPError):
        raise CalendarError(_UNCERTAIN) from None
    if response.status_code in {400, 401, 403, 404, 409}:
        raise CalendarError(_REFUSED)
    media_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    if response.status_code != 201 or media_type != "application/json":
        raise CalendarError(_UNCERTAIN)
    try:
        body = _load_json(response.content)
    except (ValueError, RecursionError):
        raise CalendarError(_UNCERTAIN) from None
    calendar_id = body.get("calendar_id") if isinstance(body, dict) else None
    if not isinstance(calendar_id, str) or not YANDEX_REST_ID.fullmatch(calendar_id) or calendar_id == access_token:
        raise CalendarError(_UNCERTAIN)
    return calendar_id
