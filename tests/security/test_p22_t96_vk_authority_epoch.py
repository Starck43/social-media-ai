"""Synthetic comparisons only. No credential, provider, database or production writer."""

from dataclasses import replace
from uuid import UUID

import pytest

from app.services.social.vk_authority_epoch import Authority, Continuity, Finalization, RefreshClaim, compare_refresh

__source_only__ = True


@pytest.fixture
def rotation():
    pin = Authority(
        tenant_id=74,
        principal_id=1,
        credential_id=31,
        owner_user_id=1,
        subject_id=91,
        app_id="63",
        mode="user",
        session_epoch=UUID(int=11),
        grant_epoch=UUID(int=16),
        active=True,
        scopes=frozenset({"wall", "groups"}),
        method_profile_sha256="b" * 64,
    )
    pending = RefreshClaim(pin.credential_id, "a" * 32, "pending", "2026-01-03T08:30:01.100000+00:00")
    return pin, pending, Finalization(pending, "vk_oauth.refresh", "committed", pin, replace(pin))


def test_same_verified_grant_across_committed_refresh(rotation):
    # Comparing twice does not spend, renew, grant or replay anything.
    assert compare_refresh(*rotation) is Continuity.UNCHANGED
    assert compare_refresh(*rotation) is Continuity.UNCHANGED


def test_comparison_is_not_a_permission_boolean():
    for value in Continuity:
        with pytest.raises(TypeError):
            bool(value)


def test_current_writer_has_no_finalization_receipt(rotation):
    pin, pending, _ = rotation
    assert compare_refresh(pin, pending, None) is Continuity.HOLD
    marker = {"id": pending.id, "state": "pending", "started_at": pending.started_at}
    assert compare_refresh(pin, pending, marker) is Continuity.HOLD
    assert compare_refresh(pin, pending, {}) is Continuity.HOLD


@pytest.mark.parametrize(
    "writer", ["vk_oauth.login", "detach", "reattach", "admin", "manual", "revoke", "recovery", "unknown", None]
)
def test_even_an_identical_row_after_another_writer_is_not_continuity(rotation, writer):
    pin, pending, receipt = rotation
    assert compare_refresh(pin, pending, replace(receipt, writer=writer)) is Continuity.HOLD


@pytest.mark.parametrize("outcome", ["pending", "failed", "cancelled", "unknown", "unreadable", "", None])
def test_pending_interrupted_or_failed_claim_never_suffices(rotation, outcome):
    pin, pending, receipt = rotation
    assert compare_refresh(pin, pending, replace(receipt, outcome=outcome)) is Continuity.HOLD


@pytest.mark.parametrize(
    "change",
    [
        dict(credential_id=32),
        dict(id="z" * 32),
        dict(state="failed"),
        dict(started_at="2026-01-03T08:30:02+00:00"),
    ],
)
def test_stale_success_cannot_match_another_claim(rotation, change):
    pin, pending, receipt = rotation
    other = replace(pending, **change)
    assert compare_refresh(pin, other, receipt) is Continuity.HOLD
    assert compare_refresh(pin, pending, replace(receipt, claim=other)) is Continuity.HOLD


@pytest.mark.parametrize(
    "change",
    [
        dict(credential_id=99),
        dict(credential_id=True),
        dict(id=""),
        dict(id="+" * 32),
        dict(state="failed"),
        dict(started_at="invalid"),
        dict(started_at="2026-01-03T08:30:01"),
    ],
)
def test_matching_invalid_or_wrong_row_claims_hold(rotation, change):
    pin, pending, receipt = rotation
    other = replace(pending, **change)
    assert compare_refresh(pin, other, replace(receipt, claim=other)) is Continuity.HOLD


@pytest.mark.parametrize(
    "change",
    [
        dict(tenant_id=75),
        dict(principal_id=2, owner_user_id=2),
        dict(subject_id=92),
        dict(app_id="64"),
        dict(credential_id=32),
        dict(scopes=frozenset({"wall"})),
        dict(scopes=frozenset({"wall", "groups", "offline"})),
        dict(method_profile_sha256="a" * 64),
        dict(session_epoch=UUID(int=12)),
        dict(grant_epoch=UUID(int=17)),
        dict(active=False),
        dict(principal_id=True),
        dict(active=1),
    ],
)
def test_observation_drift_and_fresh_grant_do_not_reauthorize_old_pin(rotation, change):
    pin, pending, receipt = rotation
    changed = replace(pin, **change)
    for before, after in ((pin, changed), (changed, pin), (changed, changed)):
        assert compare_refresh(pin, pending, replace(receipt, before=before, after=after)) is Continuity.HOLD


@pytest.mark.parametrize(
    "change",
    [
        dict(mode="api"),
        dict(mode="auto"),
        dict(mode="manual"),
        dict(tenant_id=0),
        dict(owner_user_id=3),
        dict(subject_id=None),
        dict(principal_id=True),
        dict(app_id=""),
        dict(active=False),
        dict(grant_epoch=None),
        dict(session_epoch=UUID(int=0)),
        dict(session_epoch=UUID(int=16)),
        dict(scopes=frozenset()),
        dict(scopes=frozenset({"wall groups"})),
        dict(scopes={"wall"}),
        dict(method_profile_sha256=None),
        dict(method_profile_sha256="z" * 64),
    ],
)
def test_identical_unverifiable_observations_hold(rotation, change):
    pin, pending, receipt = rotation
    invalid = replace(pin, **change)
    assert compare_refresh(invalid, pending, replace(receipt, before=invalid, after=invalid)) is Continuity.HOLD
