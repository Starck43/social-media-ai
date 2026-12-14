"""Compare offline evidence of one VK OAuth renewal. Not an authorization API.

Only a trusted writer could attest the before/after facts and a committed
finalization of the exact claim. The writer must enforce single consumption,
including races, outside this comparison. Nothing here issues, consumes or
validates a grant, contacts a provider or accepts raw credential metadata.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from re import fullmatch
from uuid import UUID


class Continuity(Enum):
    HOLD = "hold"
    UNCHANGED = "unchanged"

    def __bool__(self):
        raise TypeError("compare continuity explicitly; this is not an access decision")


@dataclass(frozen=True, slots=True, repr=False)
class Authority:
    """Verified personal session and independent, never-reused workspace grant generation."""

    tenant_id: int
    principal_id: int
    credential_id: int
    owner_user_id: int
    subject_id: int
    app_id: str
    mode: str
    session_epoch: UUID
    grant_epoch: UUID
    active: bool
    # Canonical, complete granted scopes and explicit methods + per-method
    # requirements, never OAuth requested scopes or synthetic client defaults.
    scopes: frozenset[str]
    method_profile_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class RefreshClaim:
    """Credential row identity plus the pending marker persisted before HTTP."""

    credential_id: int
    id: str
    state: str
    started_at: str


@dataclass(frozen=True, slots=True, repr=False)
class Finalization:
    """Required evidence, NOT currently produced by the VK writer."""

    claim: RefreshClaim
    writer: str
    outcome: str
    before: Authority
    after: Authority


def _complete(pin: Authority) -> bool:
    if type(pin) is not Authority or pin.active is not True:
        return False
    ids = (pin.tenant_id, pin.principal_id, pin.credential_id, pin.owner_user_id, pin.subject_id)
    return (
        all(type(key) is int and key > 0 for key in ids)
        and pin.principal_id == pin.owner_user_id
        and type(pin.mode) is str
        and pin.mode == "user"
        and type(pin.app_id) is str
        and fullmatch(r"[1-9][0-9]{0,19}", pin.app_id) is not None
        and all(type(key) is UUID and key.int != 0 for key in (pin.session_epoch, pin.grant_epoch))
        and pin.session_epoch != pin.grant_epoch
        and type(pin.scopes) is frozenset
        and 0 < len(pin.scopes) <= 64
        and all(type(scope) is str and fullmatch(r"[a-z][a-z0-9_.]{0,63}", scope) for scope in pin.scopes)
        and type(pin.method_profile_sha256) is str
        and fullmatch("[0-9a-f]{64}", pin.method_profile_sha256) is not None
    )


def _pending(claim: RefreshClaim, credential_id: int) -> bool:
    # _renew_user_token uses token_urlsafe(24), UTC isoformat and a row-level fence.
    if not (
        type(claim) is RefreshClaim
        and type(claim.credential_id) is int
        and claim.credential_id == credential_id
        and type(claim.id) is str
        and fullmatch("[A-Za-z0-9_-]{32}", claim.id)
        and type(claim.state) is str
        and claim.state == "pending"
        and type(claim.started_at) is str
        and len(claim.started_at) in (25, 32)
    ):
        return False
    try:
        started = datetime.fromisoformat(claim.started_at)
    except ValueError:
        return False
    return started.tzinfo is timezone.utc and started.isoformat() == claim.started_at


def compare_refresh(expected: Authority, pending: RefreshClaim, receipt: Finalization | None) -> Continuity:
    """Repeated comparison is deterministic. A pending claim alone proves no continuity."""
    if (
        type(receipt) is Finalization
        and type(receipt.writer) is str
        and receipt.writer == "vk_oauth.refresh"
        and type(receipt.outcome) is str
        and receipt.outcome == "committed"
        and all(_complete(pin) for pin in (expected, receipt.before, receipt.after))
        and _pending(pending, expected.credential_id)
        and _pending(receipt.claim, expected.credential_id)
        and receipt.claim == pending
        and expected == receipt.before == receipt.after
    ):
        return Continuity.UNCHANGED
    return Continuity.HOLD
