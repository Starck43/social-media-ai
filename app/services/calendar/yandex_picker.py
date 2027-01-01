"""Temporary, single-use selection after Yandex has verified a calendar grant."""

import asyncio
import secrets
from dataclasses import dataclass, field
from time import monotonic

from app.integrations.oauth.state import DEFAULT_STATE_TTL_SECONDS, OAuthStateError


@dataclass(frozen=True)
class CalendarGrant:
    tenant_id: int
    actor_id: int
    session_id: str = field(repr=False)
    client_id: str = field(repr=False)
    encrypted_bundle: str = field(repr=False)
    calendars: tuple[tuple[str, str], ...] = field(repr=False)
    from_sources: bool = False
    write_consent: bool = False
    create_bundle: str | None = field(default=None, repr=False)
    deadline: float = field(default_factory=lambda: monotonic() + DEFAULT_STATE_TTL_SECONDS, repr=False)


_pending: dict[str, tuple[CalendarGrant, float, asyncio.TimerHandle]] = {}


def discard(handle: str) -> None:
    entry = _pending.pop(handle, None)
    if entry:
        entry[2].cancel()


def current(*, tenant_id: int, actor_id: int, session_id: str):
    """One pending choice per signed-in workspace session. No token or labels in the cookie."""
    for handle, (grant, expires, _) in tuple(_pending.items()):
        if (grant.tenant_id, grant.actor_id, grant.session_id) == (tenant_id, actor_id, session_id):
            if monotonic() < expires:
                return handle, grant
            discard(handle)
    return None


def clear(*, tenant_id: int, actor_id: int, session_id: str):
    active = current(tenant_id=tenant_id, actor_id=actor_id, session_id=session_id)
    if active:
        discard(active[0])


def offer(grant: CalendarGrant) -> str:
    remaining = grant.deadline - monotonic()
    if remaining <= 0:
        raise OAuthStateError("invalid_state")
    clear(tenant_id=grant.tenant_id, actor_id=grant.actor_id, session_id=grant.session_id)
    while len(_pending) >= 512:
        discard(next(iter(_pending)))
    handle = secrets.token_urlsafe(32)
    timer = asyncio.get_running_loop().call_later(remaining, discard, handle)
    _pending[handle] = grant, grant.deadline, timer
    return handle


def consume(handle: str, *, tenant_id: int, actor_id: int, session_id: str) -> CalendarGrant:
    entry = _pending.get(handle)
    if not entry:
        raise OAuthStateError("invalid_state")
    grant, expires, _ = entry
    if (grant.tenant_id, grant.actor_id, grant.session_id) != (tenant_id, actor_id, session_id):
        raise OAuthStateError("invalid_state")
    discard(handle)
    if monotonic() >= expires:
        raise OAuthStateError("invalid_state")
    return grant
