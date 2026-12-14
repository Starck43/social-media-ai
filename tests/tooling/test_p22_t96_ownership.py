"""Offline T96 manifest contract. No database or application settings."""

import hashlib
import json
from copy import deepcopy

import pytest

from migrations.bridges.p22t96_ownership import reviewed_private_ids

__source_only__ = True


@pytest.fixture
def review(tmp_path):
    rows = [
        {
            "tenant_id": 1,
            "source_id": i,
            "row_version": "13",
            "generated_lane_snapshot": False,
            "saved_binding": True,
            "collection_history": True,
            "decision": "unresolved",
            "evidence_sha256": None,
        }
        for i in (4, 5)
    ]
    snapshot = {"database": "fixture", "schema": "t96_cycle", "relation": 9, "ownerless": rows}
    reviewed = deepcopy(snapshot)
    evidence = b"synthetic archive: 1/4 shared, 1/5 released private"
    proof = hashlib.sha256(evidence).hexdigest()
    directory = tmp_path / "evidence"
    directory.mkdir()
    artifact = directory / proof
    artifact.write_bytes(evidence)
    for row, decision in zip(reviewed["ownerless"], ("shared", "released_private"), strict=True):
        row.update(decision=decision, evidence_sha256=proof)

    def pin(value):
        raw = json.dumps(value).encode()
        path = tmp_path / "review.json"
        path.write_bytes(raw)
        return {"t96_review": str(path), "t96_review_sha256": hashlib.sha256(raw).hexdigest()}

    return snapshot, reviewed, artifact, pin


def test_only_independent_review_distinguishes_identical_history(review):
    snapshot, reviewed, _, pin = review
    assert reviewed_private_ids({"ownerless": []}, {}) == []
    with pytest.raises(RuntimeError, match="review required"):
        reviewed_private_ids(snapshot, {})
    with pytest.raises(RuntimeError, match="unresolved"):
        reviewed_private_ids(snapshot, pin(snapshot))
    assert reviewed_private_ids(snapshot, pin(reviewed)) == [5]


@pytest.mark.parametrize("drift", ["tenant_id", "row_version", "source_id", "relation", "omission", "duplicate"])
def test_stale_or_partial_review_is_rejected(review, drift):
    snapshot, reviewed, _, pin = review
    rows = reviewed["ownerless"]
    if drift == "relation":
        reviewed["relation"] += 1
    elif drift == "omission":
        rows.pop()
    elif drift == "duplicate":
        rows.append(rows[0])
    else:
        rows[0][drift] = 17
    with pytest.raises(RuntimeError, match="inventory changed"):
        reviewed_private_ids(snapshot, pin(reviewed))


def test_review_and_evidence_are_both_pinned(review):
    snapshot, reviewed, artifact, pin = review
    options = pin(reviewed)
    reviewed["ownerless"][1]["decision"] = "shared"
    pin(reviewed)
    with pytest.raises(RuntimeError, match="review digest mismatch"):
        reviewed_private_ids(snapshot, options)
    artifact.write_bytes(b"other artifact")
    with pytest.raises(RuntimeError, match="evidence digest mismatch"):
        reviewed_private_ids(snapshot, pin(reviewed))
    artifact.unlink()
    with pytest.raises(RuntimeError, match="missing independent"):
        reviewed_private_ids(snapshot, pin(reviewed))


def test_positive_generated_lane_snapshot_blocks_shared_classification(review):
    snapshot, reviewed, _, pin = review
    for data in (snapshot, reviewed):
        data["ownerless"][0]["generated_lane_snapshot"] = True
    with pytest.raises(RuntimeError, match="conflicts"):
        reviewed_private_ids(snapshot, pin(reviewed))
