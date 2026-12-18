"""Detached T99 reversal-window rehearsal. No IO, live adapter, or handback authority."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

_HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class GuardPolicy:
    rate_per_hour: int
    cooldown_seconds: int


@dataclass(frozen=True)
class Cohort:
    tenant_id: int
    legacy_task_id: int
    task_id: int
    revision: int
    legacy_definition_digest: str
    policy: GuardPolicy


@dataclass(frozen=True)
class LegacyEffect:
    tenant_id: int
    task_id: int
    action_id: int
    status: str
    created_at: datetime
    executed_at: datetime | None


@dataclass(frozen=True)
class NativeEffect:
    tenant_id: int
    task_id: int
    revision: int
    receipt_id: int
    state: str
    reserved_at: datetime
    started_at: datetime | None
    settled_at: datetime | None
    exact_receipt_verified: bool


@dataclass(frozen=True)
class DrainObservation:
    cohort: Cohort
    fence: str
    as_of: datetime
    writers_drained: bool
    inventory_complete: bool
    checkpoint_settled: bool
    legacy_policy: GuardPolicy
    native_policy: GuardPolicy
    legacy: tuple[LegacyEffect, ...]
    native: tuple[NativeEffect, ...]


@dataclass(frozen=True)
class WindowCheck:
    outcome: Literal["hold", "wait", "windows_elapsed"]
    reason: str | None = None
    rate_blocked_through: datetime | None = None  # inclusive, matching >= cutoff
    cooldown_blocked_before: datetime | None = None  # exclusive, matching elapsed < cooldown


def _utc(value):
    # A zone at zero offset now can change offset before the deadline.
    # Normalize in the trusted evidence producer, never here.
    return type(value) is datetime and value.tzinfo is timezone.utc


def _positive(value):
    return type(value) is int and value > 0


def _valid_policy(policy):
    # NativeEffectRehearsal admits rates 0..1 and cooldowns 0..86400.
    # Zero is an indefinite rate denial, not an expiring window.
    return (
        isinstance(policy, GuardPolicy)
        and type(policy.rate_per_hour) is int
        and policy.rate_per_hour == 1
        and type(policy.cooldown_seconds) is int
        and 0 <= policy.cooldown_seconds <= 86400
    )


def _valid_cohort(cohort):
    return (
        isinstance(cohort, Cohort)
        and all(_positive(v) for v in (cohort.tenant_id, cohort.legacy_task_id, cohort.task_id, cohort.revision))
        and _digest(cohort.legacy_definition_digest)
        and _valid_policy(cohort.policy)
    )


def _digest(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def check_windows(expected: Cohort, *, current_fence: str, as_of: datetime, observed: DrainObservation) -> WindowCheck:
    """Report window expiry at one current, already verified synthetic observation.

    The caller supplies independent pinned scope/policy and a verified fence and
    inventory. Supply only canonical datetime.timezone.utc timestamps. This is
    not an attestation producer, parser, authorization check,
    or counter importer. No persisted caller may consume a cached result.
    """
    if (
        not _valid_cohort(expected)
        or not isinstance(observed, DrainObservation)
        or not _valid_cohort(observed.cohort)
        or observed.cohort != expected
        or not _valid_policy(observed.legacy_policy)
        or not _valid_policy(observed.native_policy)
        or observed.legacy_policy != expected.policy
        or observed.native_policy != expected.policy
    ):
        return WindowCheck("hold", "scope_or_policy_unverified")
    if (
        not _digest(current_fence)
        or observed.fence != current_fence
        or not _utc(as_of)
        or not _utc(observed.as_of)
        or observed.as_of != as_of
        or observed.writers_drained is not True
        or observed.inventory_complete is not True
        or observed.checkpoint_settled is not True
        or not isinstance(observed.legacy, tuple)
        or not isinstance(observed.native, tuple)
    ):
        return WindowCheck("hold", "current_complete_drain_required")

    rate_anchor = cooldown_anchor = None
    seen = set()
    for row in observed.legacy:
        if (
            not isinstance(row, LegacyEffect)
            or not all(_positive(v) for v in (row.tenant_id, row.task_id, row.action_id))
            or (row.tenant_id, row.task_id) != (expected.tenant_id, expected.legacy_task_id)
            or row.action_id in seen
        ):
            return WindowCheck("hold", "legacy_scope_unverified")
        if row.status != "EXECUTED" or not all(_utc(v) for v in (row.created_at, row.executed_at)):
            return WindowCheck("hold", "legacy_outcome_unverified")
        if not row.created_at <= row.executed_at <= as_of:
            return WindowCheck("hold", "legacy_clock_unverified")
        seen.add(row.action_id)
        rate_anchor = max(rate_anchor or row.created_at, row.created_at)
        cooldown_anchor = max(cooldown_anchor or row.executed_at, row.executed_at)

    seen.clear()  # The legacy and native identity spaces are independent.
    for row in observed.native:
        if (
            not isinstance(row, NativeEffect)
            or not all(_positive(v) for v in (row.tenant_id, row.task_id, row.revision, row.receipt_id))
            or (row.tenant_id, row.task_id, row.revision) != (expected.tenant_id, expected.task_id, expected.revision)
            or row.receipt_id in seen
        ):
            return WindowCheck("hold", "native_scope_unverified")
        if (
            row.state != "settled"
            or row.exact_receipt_verified is not True
            or not all(_utc(v) for v in (row.reserved_at, row.started_at, row.settled_at))
        ):
            return WindowCheck("hold", "native_outcome_unverified")
        if not row.reserved_at <= row.started_at <= row.settled_at <= as_of:
            return WindowCheck("hold", "native_clock_unverified")
        seen.add(row.receipt_id)
        rate_anchor = max(rate_anchor or row.started_at, row.started_at)
        cooldown_anchor = max(cooldown_anchor or row.settled_at, row.settled_at)

    # Wait for every counted timestamp to expire; this does not restore capacity.
    # We do not know which ledgers contain the same effect and never sum them.
    try:
        rate = rate_anchor + _HOUR if rate_anchor is not None else None
        cooldown = (
            cooldown_anchor + timedelta(seconds=expected.policy.cooldown_seconds)
            if cooldown_anchor is not None and expected.policy.cooldown_seconds
            else None
        )
    except OverflowError:
        return WindowCheck("hold", "window_unrepresentable")
    waiting = (rate is not None and as_of <= rate) or (cooldown is not None and as_of < cooldown)
    return WindowCheck("wait" if waiting else "windows_elapsed", None, rate, cooldown)
