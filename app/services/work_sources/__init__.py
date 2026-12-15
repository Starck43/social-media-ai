"""Authorized work and calendar read-only source adapters for task types (P22-T93)."""

from .adapters import ExternalWorkReadAdapter, FirstPartyPlannerCalendarAdapter
from .contracts import (
    MAX_DISCOVERY_LIMIT,
    AuthorizedWorkRecord,
    FollowUpResult,
    WorkDiscoveryFilter,
    WorkDiscoveryPage,
    WorkProviderAccountChoice,
    WorkProviderInventoryEntry,
    WorkSourceAvailability,
    WorkSourceError,
    WorkSourceReauthRequired,
    WorkSourceRecordRestricted,
    WorkSourceUnavailable,
    WorkSourceWriteForbidden,
)
from .followup import FOLLOWUP_LINK_RELATION, create_canonical_followup_from_work_record, read_followup_provenance
from .inventory import first_party_planner_choices, inventory_work_and_calendar_providers

__all__ = [
    "AuthorizedWorkRecord",
    "ExternalWorkReadAdapter",
    "FOLLOWUP_LINK_RELATION",
    "FirstPartyPlannerCalendarAdapter",
    "FollowUpResult",
    "MAX_DISCOVERY_LIMIT",
    "WorkDiscoveryFilter",
    "WorkDiscoveryPage",
    "WorkProviderAccountChoice",
    "WorkProviderInventoryEntry",
    "WorkSourceAvailability",
    "WorkSourceError",
    "WorkSourceReauthRequired",
    "WorkSourceRecordRestricted",
    "WorkSourceUnavailable",
    "WorkSourceWriteForbidden",
    "create_canonical_followup_from_work_record",
    "first_party_planner_choices",
    "inventory_work_and_calendar_providers",
    "read_followup_provenance",
]
