"""Browser-local workspace preference. Membership, not this hint, grants access."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

COOKIE = "web_last_workspace"
MAX_AGE = 365 * 24 * 60 * 60
_MAX_ACCOUNTS = 8


def _parse_cookie(raw: str | None) -> dict[int, int]:
    if not raw or not isinstance(raw, str):
        return {}
    cleaned = raw.strip().strip('"')
    entries: dict[int, int] = {}
    for token in cleaned.split("."):
        if ":" not in token:
            continue
        uid_s, tid_s = token.split(":", 1)
        if uid_s.isascii() and uid_s.isdecimal() and tid_s.isascii() and tid_s.isdecimal():
            uid, tid = int(uid_s), int(tid_s)
            if uid > 0 and tid > 0:
                entries.pop(uid, None)
                entries[uid] = tid
    return entries


def _encode_cookie(existing: str | None, user_id: int, tenant_id: int) -> str:
    entries = _parse_cookie(existing)
    entries.pop(user_id, None)
    entries[user_id] = tenant_id
    items = list(entries.items())[-_MAX_ACCOUNTS:]
    return ".".join(f"{uid}:{tid}" for uid, tid in items)


def _is_https(request: Request) -> bool:
    url = getattr(request, "url", None)
    if getattr(url, "scheme", "") == "https":
        return True
    headers = getattr(request, "headers", None)
    if headers is not None:
        proto = str(headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
        if proto == "https":
            return True
    return False


def cookie_matches(request: Request, user_id: int | None, tenant_id: int | None) -> bool:
    if type(user_id) is not int or user_id <= 0 or type(tenant_id) is not int or tenant_id <= 0:
        return True
    cookies = getattr(request, "cookies", None) or {}
    return _parse_cookie(cookies.get(COOKIE)).get(user_id) == tenant_id


def write_workspace_cookie(request: Request, response: Response, user_id: int, tenant_id: int) -> Response:
    cookies = getattr(request, "cookies", None) or {}
    value = _encode_cookie(cookies.get(COOKIE), user_id, tenant_id)
    response.set_cookie(
        COOKIE,
        value,
        max_age=MAX_AGE,
        path="/",
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
    )
    return response


def workspace_cookie_header(request: Request, user_id: int, tenant_id: int) -> bytes:
    carrier = Response()
    write_workspace_cookie(request, carrier, user_id, tenant_id)
    prefix = f"{COOKIE}=".encode("latin-1")
    for name, value in carrier.raw_headers:
        if name.lower() == b"set-cookie" and value.startswith(prefix):
            return value
    raise RuntimeError("workspace preference cookie header missing")


def remember_workspace(request: Request, response: Response, user_id: int, tenant_id: int):
    request.session["app_tenant_id"] = tenant_id
    return write_workspace_cookie(request, response, user_id, tenant_id)


def preferred_workspace(request: Request, user_id: int | None, ids: list[int]) -> int | None:
    if not ids:
        return None
    selected = request.session.get("app_tenant_id")
    if selected in ids:
        return selected
    if user_id is not None:
        cookies = getattr(request, "cookies", None) or {}
        remembered = _parse_cookie(cookies.get(COOKIE)).get(user_id)
        if remembered in ids:
            return remembered
    return ids[0]
