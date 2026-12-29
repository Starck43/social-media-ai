from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services.task_contact_evidence import ContactEvidenceUnavailable, collect_contact_evidence


def _fixture():
    run = SimpleNamespace(
        tenant_id=1, principal_id=2, task_id=3, id=4, revision=5, result={"steps": {"read": {"status": "done"}}}
    )
    snapshot = {
        "plan": {
            "steps": [
                {
                    "name": "read",
                    "operation": "messages.read_connected",
                    "account_scope": "selected",
                    "connection_ids": [6],
                },
                {"name": "adopt", "operation": "contacts.adopt_profiles", "inputs": {"messages": ["read"]}},
            ]
        },
        "correspondence_accounts": {"read": [{"id": 6, "pin": "a" * 64}]},
    }
    return run, snapshot


def _collect(run, snapshot, rows=((6, 7, 9),), names=("read",)):
    return collect_contact_evidence(
        run=run, snapshot=snapshot, step_name="adopt", producer_names=names, outputs=(rows,)
    )


def test_evidence_keys_are_stable_and_scoped():
    run, snapshot = _fixture()
    (candidate,) = _collect(run, snapshot, rows=((6, 7, 9), (6, 7, 9)))
    assert candidate == _collect(run, snapshot)[0]
    assert len(candidate.evidence_key) == 64
    for field in ("tenant_id", "principal_id", "task_id", "id", "revision"):
        changed = deepcopy(run)
        setattr(changed, field, getattr(changed, field) + 1)
        assert _collect(changed, snapshot)[0].evidence_key != candidate.evidence_key
    snapshot["correspondence_accounts"]["read"][0]["pin"] = "b" * 64
    assert _collect(run, snapshot)[0].evidence_key != candidate.evidence_key


@pytest.mark.parametrize("rows", [((8, 7, 9),), ((6, True, 9),), ((6, 7, 9), (6, 7, 10)), ((6, 7),)])
def test_reject_unpinned_or_inconsistent_rows(rows):
    run, snapshot = _fixture()
    with pytest.raises(ContactEvidenceUnavailable):
        _collect(run, snapshot, rows=rows)


@pytest.mark.parametrize("mode", ["wrong_producer", "not_done", "all_connected", "missing_pin", "vk"])
def test_refuse_incomplete_and_unsupported_admissions(mode):
    run, snapshot = _fixture()
    names = ("read",)
    if mode == "wrong_producer":
        names = ("other",)
    elif mode == "not_done":
        run.result["steps"]["read"]["status"] = "unavailable"
    elif mode == "all_connected":
        snapshot["plan"]["steps"][0]["account_scope"] = "all_connected"
    elif mode == "missing_pin":
        snapshot["correspondence_accounts"]["read"] = []
    else:
        snapshot["correspondence_accounts"]["read"][0]["vk_history_grant"] = 12
    with pytest.raises(ContactEvidenceUnavailable):
        _collect(run, snapshot, names=names)


def test_grant_selection_never_infers_or_reuses_authority():
    from app.services.task_contact_evidence import select_contact_grants

    run, snapshot = _fixture()
    evidence = _collect(run, snapshot, rows=((6, 7, 9), (6, 8, 10)))
    (selected,) = select_contact_grants(evidence, [{"message_id": 8, "grant_id": 13}])
    assert selected.evidence.message_id == 8
    assert selected.grant_id == 13


@pytest.mark.parametrize(
    "selections",
    [
        [],
        [{"message_id": 8, "grant_id": 13}],
        [{"message_id": 7, "grant_id": True}],
        [{"message_id": 7, "grant_id": 13, "contact_id": 5}],
        [{"message_id": 7, "grant_id": 13}, {"message_id": 7, "grant_id": 14}],
    ],
)
def test_grant_selection_refuses_unbound_or_ambiguous_choices(selections):
    from app.services.task_contact_evidence import select_contact_grants

    run, snapshot = _fixture()
    with pytest.raises(ContactEvidenceUnavailable):
        select_contact_grants(_collect(run, snapshot), selections)
