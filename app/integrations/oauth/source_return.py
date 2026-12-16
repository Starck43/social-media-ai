"""Fixed UI destination only. This hint never authorizes a callback or a folder read."""

import hashlib
import secrets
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


def _web_identity(request) -> str | None:
    # Logout and workspace changes need not discard unrelated session entries.
    token = request.session.get("token")
    tenant = request.session.get("app_tenant_id")
    if not token or not tenant:
        return None
    return hashlib.sha256(f"{tenant}:{token}".encode()).hexdigest()


def remember_vk_reconnect(request, authorize_url: str) -> str | None:
    """Pair an isolated popup with the initiating page, without sharing the OAuth state."""
    state = parse_qs(urlsplit(authorize_url).query).get("state")
    identity = _web_identity(request)
    if not identity or not state or len(state) != 1:
        return None
    channel = secrets.token_hex(16)
    digest = hashlib.sha256(state[0].encode()).hexdigest()
    # Bound the signed cookie even when the user abandons several popups.
    pending = request.session.get("vk_reconnect", {})
    pending[digest] = [identity, channel, int(time.time()) + DEFAULT_STATE_TTL_SECONDS]
    request.session["vk_reconnect"] = dict(list(pending.items())[-3:])
    return channel


def consume_vk_reconnect(request, state: str) -> str | None:
    digest = hashlib.sha256(state.encode()).hexdigest()
    pending = request.session.get("vk_reconnect", {})
    marker = pending.pop(digest, None)
    if not marker:
        return None
    if not pending:
        request.session.pop("vk_reconnect")
    identity, channel, expires = marker
    if time.time() < expires and identity == _web_identity(request):
        return channel
    return None
