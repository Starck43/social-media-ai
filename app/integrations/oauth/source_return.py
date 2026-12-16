"""Fixed UI destination only. This hint never authorizes a callback or a folder read."""

import hashlib
import time
from urllib.parse import parse_qs, urlsplit

from .state import DEFAULT_STATE_TTL_SECONDS

SOURCES = "/web/sources#connect-"


def remember_source_return(request, provider: str, authorize_url: str) -> None:
    """Bind a Sources launch to the provider's opaque state in the signed browser session."""
    state = parse_qs(urlsplit(authorize_url).query).get("state")
    if state and len(state) == 1:
        request.session[f"source_return_{provider}"] = [
            hashlib.sha256(state[0].encode()).hexdigest(),
            int(time.time()) + DEFAULT_STATE_TTL_SECONDS,
        ]


def consume_source_return(request, provider: str, state: str) -> bool:
    key = f"source_return_{provider}"
    marker = request.session.get(key)
    if not marker:
        return False
    digest, expires = marker
    if time.time() >= expires:
        request.session.pop(key)
        return False
    if hashlib.sha256(state.encode()).hexdigest() != digest:
        return False
    request.session.pop(key)
    return True
