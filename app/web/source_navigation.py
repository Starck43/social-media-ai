"""Read-only source pages allowed as parents of the task editor and source settings."""

import re
from urllib.parse import unquote


def source_parent(value: str | None, *, after_delete: bool = False) -> str | None:
    """Keep filters and fragments. Only the delete form may target the wizard's list fragment."""
    if not isinstance(value, str) or len(value) > 4096 or re.search(r"[\x00-\x1f\x7f\\]", unquote(value)):
        return None
    path = re.split(r"[?#]", value, maxsplit=1)[0]
    if path in {"/web/sources/", "/sources/"}:
        return value
    if after_delete and path in {"/web/sources/dialog", "/sources/dialog", "/web/settings", "/settings"}:
        return value
    return value if re.fullmatch(r"/(?:web/)?sources(?:/[1-9][0-9]*)?", path) else None
