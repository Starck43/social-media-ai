"""Independent synthetic attestations, not account presence, payer consent or client flags."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from tests.security.p22_t96_private_rehearsal import (
    METHODS,
    READS,
    SCOPE,
    Grant,
    Hold,
    Review,
    Witnesses,
    digest,
)

NOW = datetime(2026, 12, 15, 18, tzinfo=timezone.utc)
DUE = NOW + timedelta(minutes=5)


@pytest.fixture
def sample():
    grant = Grant(
        41,
        1,
        71,
        uuid4(),
        91,
        63,
        NOW + timedelta(hours=2),
        tuple(sorted(METHODS)),
        (SCOPE,),
        tuple((method, SCOPE) for method in sorted(METHODS)),
    )
    review = Review(
        uuid4(),
        NOW,
        NOW + timedelta(hours=1),
        2,
        4,
        3,
        2,
        "vk",
        5,
        6,
        "agent",
        7,
        DUE,
        digest("definition"),
        digest("inventory"),
        grant,
    )
    return Witnesses(2, 1), review


@pytest.mark.parametrize("boundary", ["publish", *sorted(READS)])
def test_exact_review_and_current_grant_required_at_every_boundary(sample, boundary):
    witnesses, review = sample
    attested = witnesses.consent(review)
    phase = "PREPARED" if boundary == "publish" else "CANDIDATE"
    params = dict(actor=1, now=NOW, phase=phase, boundary=boundary)
    read = witnesses.keys.read
    assert read(review, attested, **params) == review.source
    for drift in (
        {"decision": uuid4()},
        {"reviewer": 1},
        {"task": 6},
        {"version": 4},
        {"revision": 1},
        {"binding": "other"},
        {"source": 9},
        {"schedule": 4},
        {"namespace": "reminder"},
        {"alias": 1},
        {"first_due": NOW},
        {"definition": digest("other")},
        {"inventory": digest("history")},
    ):
        with pytest.raises(Hold):
            read(replace(review, **drift), attested, **params)
    for drift in (
        {"tenant": 42},
        {"principal": 2},
        {"credential": 2},
        {"epoch": uuid4()},
        {"subject": 2},
        {"application": 2},
        {"expires": NOW},
    ):
        with pytest.raises(Hold):
            read(replace(review, grant=replace(review.grant, **drift)), attested, **params)
    for drift in (
        {"actor": 2},
        {"actor": True},
        {"now": review.expires},
        {"now": NOW - timedelta(seconds=1)},
        {"phase": "REVERSED"},
        {"phase": "OLD_STOPPED"},
        {"boundary": "generic"},
    ):
        with pytest.raises(Hold):
            read(review, attested, **(params | drift))


def test_unknown_permissions_and_credential_rotations_have_no_fallback(sample):
    witnesses, review = sample
    for drift in (
        {"methods": tuple(sorted(METHODS - {"newsfeed.search"}))},
        {"methods": ("newsfeed.search",)},
        {"mapping": ()},
        {"scopes": ()},
        {"epoch": None},
        {"expires": DUE},
    ):
        changed = replace(review, grant=replace(review.grant, **drift))
        with pytest.raises(Hold):
            witnesses.keys.read(
                changed, witnesses.consent(changed), actor=1, now=NOW, phase="CANDIDATE", boundary="fetch"
            )


def test_no_self_approval_or_untrusted_key_even_on_matching_ids(sample):
    witnesses, review = sample
    proof = witnesses.consent(review)
    other = Witnesses(2, 1).consent(review)
    params = dict(actor=1, now=NOW, phase="CANDIDATE", boundary="fetch")
    for forged in (replace(proof, issuer=other.issuer), replace(proof, reviewer=other.reviewer)):
        with pytest.raises(Hold):
            witnesses.keys.read(review, forged, **params)
    for keys in (replace(witnesses.keys, operator=witnesses.keys.reviewer), replace(witnesses.keys, reviewer_id=1)):
        with pytest.raises(Hold):
            keys.read(review, proof, **params)


def test_both_independent_approvals_cover_exact_direction_cursor_and_settlement(sample):
    witnesses, review = sample
    receipt = digest("one settled occurrence")
    forward = witnesses.approve(review, "PREPARED", DUE)
    reverse = witnesses.approve(review, "CANDIDATE", DUE)
    after = DUE + timedelta(minutes=5)
    settled = witnesses.approve(review, "CANDIDATE", after, receipt)
    params = dict(actor=1, now=NOW, phase="PREPARED", cursor=DUE, receipt=None, signatures=forward)

    def move(**changes):
        return witnesses.keys.handoff(review, witnesses.consent(review), **(params | changes))

    assert move() == ("OLD_STOPPED", "CANDIDATE")
    assert move(phase="CANDIDATE", signatures=reverse) == ("REVERSED",)
    assert move(phase="CANDIDATE", now=DUE, cursor=after, receipt=receipt, signatures=settled) == ("REVERSED",)
    for drift in (
        {"signatures": (forward[0], forward[0])},
        {"signatures": reverse},
        {"phase": "REVERSED"},
        {"phase": "CANDIDATE"},
        {"cursor": after},
        {"now": DUE},
        {"receipt": receipt},
        {"phase": "CANDIDATE", "now": DUE, "cursor": after, "receipt": digest("other"), "signatures": settled},
    ):
        with pytest.raises(Hold):
            move(**drift)
