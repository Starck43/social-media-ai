"""Synthetic record shapes only: no test can authenticate, issue or consume."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

from app.services.social.vk_finalization_contract import (
    CurrentObservation,
    Gap,
    IssuerStatement,
    ReviewStatement,
    Role,
    SearchBinding,
    UseState,
    evidence_gaps,
)

_NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
_MINUTE = timedelta(minutes=1)


def _uuid(n):
    return UUID(int=n)


@pytest.fixture
def described():
    pin = SearchBinding(
        8, 10, 12, _uuid(1), 14, "16", "newsfeed.search", _uuid(2), frozenset({"fixture"}), frozenset({"fixture"})
    )
    # These are descriptors of a possible future evidence packet, not evidence.
    issuer = IssuerStatement(
        _uuid(3), pin, _uuid(4), _uuid(5), Role.ISSUER, _NOW - 4 * _MINUTE, _NOW - 3 * _MINUTE, _NOW + 2 * _MINUTE, True
    )
    review = ReviewStatement(_uuid(3), pin, _uuid(5), _uuid(6), Role.REVIEWER, _NOW - 2 * _MINUTE, _NOW + _MINUTE)
    return pin, issuer, review, CurrentObservation(_uuid(3), pin, _NOW - _MINUTE, True, False, UseState.UNUSED)


def _gaps(*packet):
    result = evidence_gaps(*packet, now=_NOW)
    assert Gap.NO_TRUST_SOURCE in result
    return result


def test_consistency_even_after_recreating_packet_does_not_establish_trust(described):
    assert _gaps(*described) == _gaps(*(replace(record) for record in described)) == frozenset({Gap.NO_TRUST_SOURCE})


def test_objects_are_immutable_and_hide_fields_in_repr(described):
    pin = described[0]
    with pytest.raises(FrozenInstanceError):
        pin.owner_id = 999
    assert "fixture" not in repr(pin)
    assert "credential_id=" not in repr(pin)
    assert "binding=" not in repr(described[1])


@pytest.mark.parametrize("field", [1, 2, 3])
def test_missing_record_is_not_evidence(described, field):
    packet = list(described)
    packet[field] = None
    assert (Gap.FINALIZATION, Gap.REVIEW, Gap.CURRENT_STATE)[field - 1] in _gaps(*packet)


def test_mutable_vault_meta_and_generation_do_not_become_a_statement(described):
    pin, _, review, current = described
    meta = {"scope": "fixture", "user_id": 14, "vk_search_generation": pin.generation}
    assert Gap.FINALIZATION in _gaps(pin, meta, review, current)


@pytest.mark.parametrize(
    "update",
    [
        {"tenant_id": 18},
        {"owner_id": 20},
        {"credential_id": 22},
        {"generation": _uuid(23)},
        {"vk_subject_id": 24},
        {"vk_app_id": "26"},
        {"method": "groups.search"},
        {"policy_revision": _uuid(27)},
        {"effective_scopes": frozenset({"fixture", "other"})},
        {"required_scopes": frozenset()},
    ],
)
def test_pin_must_match_every_binding_fact(described, update):
    pin, issuer, review, current = described
    other_pin = replace(pin, **update)
    assert Gap.FINALIZATION in _gaps(pin, replace(issuer, binding=other_pin), review, current)
    assert Gap.REVIEW in _gaps(pin, issuer, replace(review, binding=other_pin), current)
    assert Gap.CURRENT_STATE in _gaps(pin, issuer, review, replace(current, binding=other_pin))


@pytest.mark.parametrize(
    "update",
    [
        {"effective_scopes": frozenset()},
        {"effective_scopes": frozenset({"other"})},
        {"generation": _uuid(0)},
        {"tenant_id": True},
    ],
)
def test_incomplete_expected_binding(described, update):
    pin, *rest = described
    assert Gap.BINDING in _gaps(replace(pin, **update), *rest)


@pytest.mark.parametrize(
    "update",
    [
        {"authorization_code_finalized": False},
        {"committed_at": _NOW + _MINUTE},
        {"committed_at": _NOW.replace(tzinfo=None)},
        {"issued_at": _NOW - 5 * _MINUTE},
        {"issued_at": _NOW + _MINUTE},
        {"expires_at": _NOW},
    ],
)
def test_only_finalized_unexpired_authorization_code_descriptor(described, update):
    pin, issuer, review, current = described
    assert Gap.FINALIZATION in _gaps(pin, replace(issuer, **update), review, current)


@pytest.mark.parametrize(
    "update",
    [
        {"reviewer_id": _uuid(4)},  # finalizer
        {"reviewer_id": _uuid(5)},  # issuer
        {"issuer_id": _uuid(9)},  # another statement author
        {"role": Role.ISSUER},
    ],
)
def test_roles_and_provenance_are_independently_described(described, update):
    pin, issuer, review, current = described
    assert Gap.ROLE_SEPARATION in _gaps(pin, issuer, replace(review, **update), current)


@pytest.mark.parametrize(
    "update",
    [
        {"finalization_id": _uuid(99)},
        {"reviewed_at": _NOW - 4 * _MINUTE},
        {"expires_at": _NOW + 3 * _MINUTE},
        {"expires_at": _NOW},
    ],
)
def test_review_is_for_that_finalization_and_lives_within_it(described, update):
    pin, issuer, review, current = described
    assert Gap.REVIEW in _gaps(pin, issuer, replace(review, **update), current)


@pytest.mark.parametrize(
    "update",
    [
        {"finalization_id": _uuid(99)},
        {"observed_at": _NOW - 4 * _MINUTE},
        {"observed_at": _NOW + _MINUTE},
        {"active": False},
        {"revoked": True},
        {"use": UseState.UNKNOWN},
        {"use": UseState.CONSUMED},
    ],
)
def test_current_state_must_match_remain_active_and_report_unconsumed(described, update):
    pin, issuer, review, current = described
    assert Gap.CURRENT_STATE in _gaps(pin, issuer, review, replace(current, **update))
