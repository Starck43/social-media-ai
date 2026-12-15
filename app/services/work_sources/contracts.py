"""Typed read-only contracts and fail-closed errors for work/calendar task sources (P22-T93)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

MAX_DISCOVERY_LIMIT = 50


class WorkSourceAvailability(StrEnum):
    """Honest availability state for a work/calendar provider or bound account."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    REAUTH_REQUIRED = "reauth_required"
    PROVIDER_DISABLED = "provider_disabled"


class WorkSourceError(RuntimeError):
    """Base fail-closed error for work/calendar source operations."""

    def __init__(
        self,
        code: str,
        *,
        availability: WorkSourceAvailability = WorkSourceAvailability.UNAVAILABLE,
        provider_id: str | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.availability = availability
        self.provider_id = provider_id


class WorkSourceReauthRequired(WorkSourceError):
    def __init__(self, code: str = "reauth_required", *, provider_id: str | None = None) -> None:
        super().__init__(code, availability=WorkSourceAvailability.REAUTH_REQUIRED, provider_id=provider_id)


class WorkSourceUnavailable(WorkSourceError):
    def __init__(
        self,
        code: str = "provider_unavailable",
        *,
        availability: WorkSourceAvailability = WorkSourceAvailability.UNAVAILABLE,
        provider_id: str | None = None,
    ) -> None:
        super().__init__(code, availability=availability, provider_id=provider_id)


class WorkSourceRecordRestricted(WorkSourceError):
    """Raised when an upstream item is hidden, missing, or inaccessible — never treated as empty success."""

    def __init__(self, code: str = "record_restricted", *, provider_id: str | None = None) -> None:
        super().__init__(code, availability=WorkSourceAvailability.UNAVAILABLE, provider_id=provider_id)


class WorkSourceWriteForbidden(WorkSourceError):
    """Raised on any attempt to mutate upstream state through a read-only work source adapter."""

    def __init__(self, code: str = "external_write_forbidden", *, provider_id: str | None = None) -> None:
        super().__init__(code, availability=WorkSourceAvailability.PROVIDER_DISABLED, provider_id=provider_id)


@dataclass(frozen=True)
class WorkProviderAccountChoice:
    connection_id: int
    label: str
    availability: WorkSourceAvailability
    reason: str
    selectable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "connection_id": self.connection_id,
            "label": self.label,
            "availability": self.availability.value,
            "reason": self.reason,
            "selectable": self.selectable,
        }


@dataclass(frozen=True)
class WorkProviderInventoryEntry:
    provider_id: str
    label: str
    category: Literal["planner_calendar", "external_calendar", "external_work", "crm"]
    availability: WorkSourceAvailability
    reason: str
    selectable: bool = False
    read_only: bool = True
    fixture_only: bool = False
    accounts: tuple[WorkProviderAccountChoice, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "label": self.label,
            "category": self.category,
            "availability": self.availability.value,
            "reason": self.reason,
            "selectable": self.selectable,
            "read_only": self.read_only,
            "fixture_only": self.fixture_only,
            "accounts": [account.to_dict() for account in self.accounts],
        }


@dataclass(frozen=True)
class AuthorizedWorkRecord:
    """Read-only projection of an authorized first-party or upstream work/calendar record."""

    provider_id: str
    source_kind: Literal["planner_task", "calendar_event", "external_task"]
    connection_id: int | None
    external_id: str
    source_key: str
    title: str
    status: str
    due_at: str | None = None
    upstream_url: str | None = None
    evidence: Literal["first_party", "fixture", "live"] = "first_party"
    read_only: bool = True


@dataclass(frozen=True)
class WorkDiscoveryFilter:
    """Bounded discovery filter (search, status, cursor, limit <= 50)."""

    query: str | None = None
    status: Literal["open", "done", "all"] = "all"
    cursor: str | None = None
    limit: int = 25

    def __post_init__(self) -> None:
        if type(self.limit) is not int or not (1 <= self.limit <= MAX_DISCOVERY_LIMIT):
            raise ValueError(f"limit must be an integer between 1 and {MAX_DISCOVERY_LIMIT}")
        if self.query is not None:
            cleaned = self.query.strip()
            object.__setattr__(self, "query", cleaned[:120] if cleaned else None)
        if self.cursor is not None:
            cleaned_cursor = self.cursor.strip()
            object.__setattr__(self, "cursor", cleaned_cursor[:120] if cleaned_cursor else None)


@dataclass(frozen=True)
class WorkDiscoveryPage:
    provider_id: str
    scope: str
    availability: WorkSourceAvailability
    items: tuple[AuthorizedWorkRecord, ...] = ()
    next_cursor: str | None = None
    truncated: bool = False
    read_only: bool = True
    evidence: Literal["first_party", "fixture", "live"] = "first_party"


@dataclass(frozen=True)
class FollowUpResult:
    """Provenance record for a canonical local follow-up citing an authorized upstream record."""

    task_id: int
    source_object_id: int
    relation: str
    source_key: str
    provider_id: str
    created: bool
    provenance: dict[str, Any] = field(default_factory=dict)
