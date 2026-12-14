"""Only detached evidence comparisons; no database, application startup or network."""

from datetime import datetime, timedelta, timezone

import pytest

from scripts.rehearse_source_ownership import LaneEvidence

__source_only__ = True


@pytest.fixture
def pins():
    return dict(
        tenant_id=13,
        principal_id=2,
        alias_id=4,
        schedule_id=11,
        task_id=14,
        task_version=3,
        source_id=19,
        billing_consent_id=24,
        billing_version=1,
        due=datetime(2030, 1, 1, tzinfo=timezone.utc),
        snapshot_digest="b" * 64,
    )


def test_even_exact_evidence_is_not_authority(pins):
    evidence = LaneEvidence(**pins)
    report = evidence.hold()
    assert report == {"status": "hold", "reason": "private_resolver_required", "digest": evidence.digest}
    assert evidence.hold(report["digest"]) == report
    assert len(report["digest"]) == 64
    assert report["digest"] != pins["snapshot_digest"]


@pytest.mark.parametrize(
    "field",
    [
        "tenant_id",
        "principal_id",
        "alias_id",
        "schedule_id",
        "task_id",
        "task_version",
        "source_id",
        "billing_consent_id",
        "billing_version",
        "due",
        "snapshot_digest",
    ],
)
def test_each_pin_participates_in_the_review(pins, field):
    reviewed = LaneEvidence(**pins)
    if field == "due":
        pins[field] += timedelta(seconds=1)
    elif field == "snapshot_digest":
        pins[field] = "d" * 64
    else:
        pins[field] += 1
    assert LaneEvidence(**pins).hold(reviewed.digest) == {"status": "hold", "reason": "evidence_drift"}


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("schedule_id", False),
        ("task_version", True),
        ("tenant_id", 0),
        ("alias_id", -1),
        ("source_id", "19"),
        ("billing_consent_id", 24.0),
        ("due", datetime(2030, 1, 1)),
        ("snapshot_digest", "x" * 64),
    ],
)
def test_malformed_identity_cannot_equal_a_real_pin(pins, field, bad):
    pins[field] = bad
    with pytest.raises(ValueError, match="invalid_evidence"):
        LaneEvidence(**pins)
