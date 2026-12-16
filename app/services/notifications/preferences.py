"""Validation and defaults for personal notification presentation settings."""

from __future__ import annotations

import re

DEFAULTS = {
    "version": 1,
    "connections": True,
    "tasks": True,
    "popup": False,
    "quiet": False,
    "start": "22:00",
    "end": "08:00",
}
DISPLAY_DEFAULTS = {
    "version": 2,
    "tasks": True,
    "popup": True,
    "quiet": False,
    "start": "22:00",
    "end": "08:00",
    "categories": {
        "results": "center",
        "errors": "popup",
        "connections": "popup",
        "reminders": "popup",
        "approvals": "popup",
        "digests": "center",
        "delivery": "popup",
        "limits": "popup",
    },
}
_CLOCK = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


def validate(value: object) -> dict | None:
    if not isinstance(value, dict) or type(value.get("version")) is not int:
        return None
    if value["version"] == 1:
        if value.keys() != DEFAULTS.keys() or type(value["connections"]) is not bool:
            return None
    elif value["version"] == 2 and value.keys() == DISPLAY_DEFAULTS.keys():
        choices = value["categories"]
        if not isinstance(choices, dict) or choices.keys() != DISPLAY_DEFAULTS["categories"].keys():
            return None
        if any(mode not in ("off", "center", "popup") for mode in choices.values()):
            return None
    else:
        return None
    if any(type(value[key]) is not bool for key in ("popup", "quiet", "tasks")):
        return None
    if any(not isinstance(value[key], str) or not _CLOCK.fullmatch(value[key]) for key in ("start", "end")):
        return None
    if value["quiet"] and value["start"] == value["end"]:
        return None
    return value


def from_row(row) -> dict:
    fields = DEFAULTS if row.version == 1 else DISPLAY_DEFAULTS
    return {key: getattr(row, key) for key in fields}
