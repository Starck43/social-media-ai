"""Offline synthetic reversal inventory: exact windows, no authorization or IO."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

import pytest

from scripts.p22_t99_reversal_window import (
    Cohort,
    DrainObservation,
    GuardPolicy,
    LegacyEffect,
    NativeEffect,
    WindowCheck,
    check_windows,
)

__source_only__ = True

BASE = datetime(2026, 12, 18, 10, 55, tzinfo=timezone.utc)
START = BASE + timedelta(minutes=59)
SETTLED = START + timedelta(minutes=4)
POLICY = GuardPolicy(1, 3600)
COHORT = Cohort(7, 20, 20, 3, "a" * 64, POLICY)
FENCE = "b" * 64
LEGACY = LegacyEffect(7, 20, 99, "EXECUTED", BASE, START)
NATIVE = NativeEffect(7, 20, 3, 99, "settled", BASE, START, SETTLED, True)


def _observe(at, **changes):
    return replace(
        DrainObservation(COHORT, FENCE, at, True, True, True, POLICY, POLICY, (LEGACY,), (NATIVE,)),
        **changes,
    )


def _check(at, **changes):
    return check_windows(COHORT, current_fence=FENCE, as_of=at, observed=_observe(at, **changes))


def test_late_start_and_settlement_wait_out_both_windows():
    rate_boundary = START + timedelta(hours=1)
    cooldown_boundary = SETTLED + timedelta(hours=1)
    waiting = WindowCheck("wait", None, rate_boundary, cooldown_boundary)
    assert _check(BASE + timedelta(minutes=65)) == waiting
    assert _check(rate_boundary + timedelta(seconds=1)) == waiting
    assert _check(cooldown_boundary) == replace(waiting, outcome="windows_elapsed")


def test_rate_cutoff_is_inclusive_and_cooldown_cutoff_is_exclusive():
    scope = replace(COHORT, policy=GuardPolicy(1, 0))
    end = START + timedelta(hours=1)
    snapshot = _observe(end, cohort=scope, legacy_policy=scope.policy, native_policy=scope.policy)
    assert check_windows(scope, current_fence=FENCE, as_of=end, observed=snapshot) == WindowCheck(
        "wait", None, end, None
    )
    after = end + timedelta(microseconds=1)
    assert check_windows(
        scope, current_fence=FENCE, as_of=after, observed=replace(snapshot, as_of=after)
    ) == WindowCheck("windows_elapsed", None, end, None)


def test_cold_complete_drain_and_legacy_only_control():
    assert _check(BASE, legacy=(), native=()) == WindowCheck("windows_elapsed")
    end = START + timedelta(hours=1)
    assert _check(end, native=()) == WindowCheck("windows_elapsed", None, BASE + timedelta(hours=1), end)


@pytest.mark.parametrize(
    ("side", "values", "reason"),
    [
        ("native", (replace(NATIVE, state="started", settled_at=None),), "native_outcome_unverified"),
        ("native", (replace(NATIVE, state="reserved", started_at=None, settled_at=None),), "native_outcome_unverified"),
        ("native", (replace(NATIVE, exact_receipt_verified=False),), "native_outcome_unverified"),
        ("native", (replace(NATIVE, revision=2),), "native_scope_unverified"),
        ("native", (replace(NATIVE, tenant_id=8),), "native_scope_unverified"),
        ("native", (NATIVE, NATIVE), "native_scope_unverified"),
        ("native", (replace(NATIVE, settled_at=BASE),), "native_clock_unverified"),
        ("legacy", (replace(LEGACY, status="UNKNOWN", executed_at=None),), "legacy_outcome_unverified"),
        ("legacy", (replace(LEGACY, status="APPROVED", executed_at=None),), "legacy_outcome_unverified"),
        ("legacy", (replace(LEGACY, task_id=21),), "legacy_scope_unverified"),
        ("legacy", (replace(LEGACY, executed_at=START.replace(tzinfo=None)),), "legacy_outcome_unverified"),
        ("legacy", (replace(LEGACY, executed_at=BASE - timedelta(seconds=1)),), "legacy_clock_unverified"),
    ],
)
def test_aged_unknown_or_out_of_scope_evidence_has_no_expiry(side, values, reason):
    far_later = BASE + timedelta(days=30)
    assert _check(far_later, **{side: values}) == WindowCheck("hold", reason)


@pytest.mark.parametrize(
    "changes",
    [
        {"writers_drained": False},
        {"writers_drained": 1},
        {"checkpoint_settled": False},
        {"inventory_complete": False},
        {"as_of": BASE},
        {"fence": "c" * 64},
    ],
)
def test_empty_inventory_does_not_hide_incomplete_or_stale_drain(changes):
    assert _check(BASE + timedelta(hours=5), legacy=(), native=(), **changes) == WindowCheck(
        "hold", "current_complete_drain_required"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"cohort": replace(COHORT, revision=4)},
        {"cohort": replace(COHORT, legacy_definition_digest="c" * 64)},
        {"legacy_policy": replace(POLICY, rate_per_hour=3)},
        {"native_policy": replace(POLICY, cooldown_seconds=30)},
    ],
)
def test_stale_definition_or_guard_drift_cannot_use_empty_windows(changes):
    assert _check(BASE + timedelta(hours=5), legacy=(), native=(), **changes) == WindowCheck(
        "hold", "scope_or_policy_unverified"
    )


@pytest.mark.parametrize(
    "policy",
    [
        GuardPolicy(0, 0),
        GuardPolicy(2, 0),
        GuardPolicy(1, -1),
        GuardPolicy(1, 86401),
        GuardPolicy(1, 10**100),
        GuardPolicy(1, False),
        GuardPolicy(True, 0),
    ],
)
def test_empty_inventory_refuses_malformed_or_unsupported_policy(policy):
    scope = replace(COHORT, policy=policy)
    snapshot = _observe(BASE, cohort=scope, legacy_policy=policy, native_policy=policy, legacy=(), native=())
    assert check_windows(scope, current_fence=FENCE, as_of=BASE, observed=snapshot) == WindowCheck(
        "hold", "scope_or_policy_unverified"
    )


@pytest.mark.parametrize("seconds", [0, 86400])
def test_both_supported_cooldown_endpoints_allow_a_complete_cold_observation(seconds):
    policy = GuardPolicy(1, seconds)
    scope = replace(COHORT, policy=policy)
    snapshot = _observe(BASE, cohort=scope, legacy_policy=policy, native_policy=policy, legacy=(), native=())
    assert check_windows(scope, current_fence=FENCE, as_of=BASE, observed=snapshot) == WindowCheck("windows_elapsed")


def test_invalid_timezone_offset_is_not_a_verifiable_clock():
    class UnusableTZ(tzinfo):
        def utcoffset(self, _value):
            return timedelta(days=1)

    invalid = BASE.replace(tzinfo=UnusableTZ())
    assert _check(invalid, legacy=(), native=()) == WindowCheck("hold", "current_complete_drain_required")


def test_representable_policy_near_datetime_max_holds_without_a_finite_bound():
    at = datetime.max.replace(tzinfo=timezone.utc)
    legacy = (replace(LEGACY, created_at=at - timedelta(minutes=1), executed_at=at),)
    assert _check(at, legacy=legacy, native=()) == WindowCheck("hold", "window_unrepresentable")


def test_london_spring_forward_cannot_shorten_native_cooldown():
    start = datetime(2026, 3, 29, 0, 30, tzinfo=timezone.utc)
    local_settlement = start.astimezone(ZoneInfo("Europe/London"))
    assert local_settlement.utcoffset() == timedelta(0)
    checked = start + timedelta(minutes=75)
    policy = GuardPolicy(1, 7200)
    scope = replace(COHORT, policy=policy)
    row = replace(NATIVE, reserved_at=start, started_at=start, settled_at=local_settlement)
    window = _observe(checked, cohort=scope, legacy_policy=policy, native_policy=policy, legacy=(), native=(row,))
    assert check_windows(scope, current_fence=FENCE, as_of=checked, observed=window) == WindowCheck(
        "hold", "native_outcome_unverified"
    )

    normalized = replace(window, native=(replace(row, settled_at=start),))
    cooldown_end = start + timedelta(hours=2)
    assert check_windows(scope, current_fence=FENCE, as_of=checked, observed=normalized) == WindowCheck(
        "wait", None, start + timedelta(hours=1), cooldown_end
    )
    assert check_windows(
        scope, current_fence=FENCE, as_of=cooldown_end, observed=replace(normalized, as_of=cooldown_end)
    ) == WindowCheck("windows_elapsed", None, start + timedelta(hours=1), cooldown_end)


@pytest.mark.parametrize(
    ("side", "field", "reason"),
    [
        ("legacy", "created_at", "legacy_outcome_unverified"),
        ("legacy", "executed_at", "legacy_outcome_unverified"),
        ("native", "reserved_at", "native_outcome_unverified"),
        ("native", "started_at", "native_outcome_unverified"),
        ("native", "settled_at", "native_outcome_unverified"),
    ],
)
def test_all_ledger_timestamps_require_canonical_utc(side, field, reason):
    row = LEGACY if side == "legacy" else NATIVE
    alternate_utc = getattr(row, field).astimezone(ZoneInfo("Etc/UTC"))
    assert _check(SETTLED, **{side: (replace(row, **{field: alternate_utc}),)}) == WindowCheck("hold", reason)


def test_both_as_of_clocks_refuse_noncanonical_zero_offset():
    alternate_utc = SETTLED.astimezone(ZoneInfo("Etc/UTC"))
    noncanonical_observation = replace(_observe(SETTLED), as_of=alternate_utc)
    assert check_windows(COHORT, current_fence=FENCE, as_of=SETTLED, observed=noncanonical_observation) == WindowCheck(
        "hold", "current_complete_drain_required"
    )
    assert check_windows(COHORT, current_fence=FENCE, as_of=alternate_utc, observed=_observe(SETTLED)) == WindowCheck(
        "hold", "current_complete_drain_required"
    )
