"""Typed capability contract for provider-backed tasks (P22-T11).

Pure types only: no database, network or provider SDK. A concrete provider adapter (a future CRM/tracker driver)
implements :class:`ExternalTaskAdapter`; the shared task window consumes only these types.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable


class SourceAvailability(StrEnum):
    """State of the upstream source, shown in the same window as the task."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    REAUTH_REQUIRED = "reauth_required"
    PROVIDER_ERROR = "provider_error"


class TransitionOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    PENDING = "pending"  # accepted upstream, not yet confirmed: never presented as success
    CONFLICT = "conflict"  # stale conflict token
    REJECTED = "rejected"
    UNKNOWN = "unknown"  # acknowledgement lost; reconcile from upstream before any resend


class ExternalTaskError(RuntimeError):
    """Value-safe provider error carrying a stable ``code``."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


class ProviderUnavailable(ExternalTaskError):
    def __init__(self, availability: SourceAvailability = SourceAvailability.UNAVAILABLE) -> None:
        super().__init__("source_" + availability.value)
        self.availability = availability


class ProviderConflict(ExternalTaskError):
    def __init__(self) -> None:
        super().__init__("conflict_token_stale")


@dataclass(frozen=True)
class ExternalTaskRef:
    """Identity of an upstream item: the *connection* scopes the external ID, never the ID alone."""

    connection_id: int
    external_id: str

    def __post_init__(self) -> None:
        if type(self.connection_id) is not int or self.connection_id <= 0:
            raise ValueError("connection_id must be a positive integer")
        if not isinstance(self.external_id, str) or not self.external_id.strip():
            raise ValueError("external_id must be a non-empty string")
        # canonical form: eq, hash, key and adapter lookups must all see the same identifier
        object.__setattr__(self, "external_id", self.external_id.strip())

    @property
    def key(self) -> str:
        return f"external:{self.connection_id}:{self.external_id}"


@dataclass(frozen=True)
class Attribution:
    assignee: str | None = None
    author: str | None = None


@dataclass(frozen=True)
class TransitionOption:
    """A workflow transition the provider offers for the issue's current state."""

    code: str
    label: str
    to_status: str


@dataclass(frozen=True)
class ExternalTaskSummary:
    ref: ExternalTaskRef
    title: str
    status: str
    attribution: Attribution = field(default_factory=Attribution)
    upstream_url: str | None = None
    fetched_at: datetime | None = None
    conflict_token: str | None = None  # provider version/etag of the state that was read


@dataclass(frozen=True)
class ExternalTaskDetail:
    summary: ExternalTaskSummary
    offered_transitions: tuple[TransitionOption, ...] = ()


@dataclass(frozen=True)
class ExternalTaskPage:
    items: tuple[ExternalTaskSummary, ...] = ()
    next_cursor: str | None = None
    availability: SourceAvailability = SourceAvailability.AVAILABLE
    error_code: str | None = None


@dataclass(frozen=True)
class TransitionResult:
    outcome: TransitionOutcome
    receipt: str | None = None
    new_conflict_token: str | None = None


@dataclass(frozen=True)
class AdapterCapabilities:
    """What the adapter declares. ``transition`` is meaningful only when ``released`` is true."""

    list_detail: bool = True
    transition: bool = False
    released: bool = False  # explicit release of the *write* adapter; fixtures are never released
    fixture_only: bool = False  # evidence label: contract fixture, not an actual provider


@runtime_checkable
class ExternalTaskAdapter(Protocol):
    capabilities: AdapterCapabilities

    async def list_tasks(
        self, connection_id: int, *, cursor: str | None = None, limit: int = 50
    ) -> ExternalTaskPage: ...

    async def get_task(self, ref: ExternalTaskRef) -> ExternalTaskDetail: ...

    async def transition(
        self, ref: ExternalTaskRef, transition_code: str, *, conflict_token: str | None, idempotency_key: str
    ) -> TransitionResult: ...
