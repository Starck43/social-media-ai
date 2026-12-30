"""Validate the configured Google redirect origin, independent of request headers."""

from urllib.parse import urlsplit


def google_origin(value: str, *, gmail: bool = False) -> str | None:
    if any(c.isspace() or ord(c) < 32 or c in "\\?#@" for c in value):
        return None
    try:
        url = urlsplit(value)
        if not url.hostname or url.path not in ("", "/") or url.port == 0 or url.netloc.endswith(":"):
            return None
        if url.scheme == "http":
            if url.hostname not in {"localhost", "127.0.0.1", "::1"}:
                return None
        elif url.scheme != "https" or (gmail and url.port not in (None, 443)):
            return None
        return f"{url.scheme}://{url.netloc}"
    except ValueError:
        return None
