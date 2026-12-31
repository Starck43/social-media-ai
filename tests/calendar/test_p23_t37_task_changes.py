"""Only the original, successful task creation receipt can authorize a later preview."""

from types import SimpleNamespace

import pytest

from app.services.calendar.task_changes import ChangeRequest, check_receipt, current_fields, preview_change
from app.services.calendar.task_events import _verify
from app.services.commands.registry import canonical_payload_hash
from app.services.planner.tasks import PlannerConflict

EVENT = "019eb15f-5bb9-7a98-b605-e9a81961f7c4"
BASE = dict(task_id=1, expected_version=2, connection_id=3, event_id=4)
UPDATE = dict(change="update", title="Review", start="2027-05-01T13:00", end="2027-05-01T14:00", timezone="UTC")


def receipt():
    from app.services.calendar.service import CAPABILITY

    payload = {"operation": "upsert", "canonical_task_id": 1, "event_id": 4, "request_hash": "a" * 64}
    refs = ["calendar:4"]
    value = canonical_payload_hash(CAPABILITY, refs, payload)
    return SimpleNamespace(
        id=5,
        capability=CAPABILITY,
        payload=payload,
        target_refs=refs,
        payload_hash=value,
        approved_payload_hash=value,
        actor_user_id=7,
        approved_user_id=7,
        idempotency_key="task-event:" + payload["request_hash"],
    )


def snapshot():
    return dict(
        external_id=EVENT,
        etag="v1",
        deleted=False,
        payload=dict(
            summary="Before",
            description="private",
            start=dict(dateTime="2027-05-01T09:00:00+00:00", timeZone="UTC"),
            end=dict(dateTime="2027-05-01T10:00:00+00:00", timeZone="UTC"),
        ),
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("approved_user_id", 9),
        ("idempotency_key", "manual"),
        ("target_refs", ["calendar:5"]),
        ("approved_payload_hash", "x"),
        ("payload_hash", "x"),
    ],
)
def test_invalid_creation_proof(field, value):
    command = receipt()
    check_receipt(command, 1, 4, 7)
    setattr(command, field, value)
    with pytest.raises(PlannerConflict):
        check_receipt(command, 1, 4, 7)


@pytest.mark.parametrize(
    "field,value",
    [
        ("external_id", EVENT + "@2027-01-01"),
        ("deleted", True),
        ("etag", None),
        ("payload", {"start": {"date": "2027-01-01"}}),
    ],
)
def test_snapshot_refuses_unsupported_event(field, value):
    with pytest.raises(PlannerConflict):
        current_fields({**snapshot(), field: value}, EVENT)


@pytest.mark.parametrize(
    "bad",
    [
        dict(change="delete", title="x"),
        dict(change="update"),
        dict(change="create"),
        {**UPDATE, "start": "2027-05-01T15:00"},
        {**UPDATE, "title": "  "},
        {**UPDATE, "timezone": "Not/AZone"},
        {**UPDATE, "start": "2027-03-14T02:30", "timezone": "America/New_York"},
    ],
)
def test_invalid_request(bad):
    with pytest.raises(ValueError):
        ChangeRequest(**BASE, **bad).desired()


def test_confirmation_binds_snapshot_grant_operation_and_target():
    update = ChangeRequest(**BASE, **UPDATE)
    delete = ChangeRequest(**BASE, change="delete")
    args = dict(
        identity=(8, 7),
        destination="Work",
        grant="grant-1",
        receipt_id=5,
        version=6,
        external_id=EVENT,
        snapshot=snapshot(),
    )
    result, fingerprint = preview_change(update, **args)
    assert result["before"]["title"] == "Before" and result["title"] == "Review"
    assert "private" not in str(result) and EVENT not in str(result)
    _verify(result["confirmation"], fingerprint, 600)
    removed, _ = preview_change(delete, **args)
    assert removed["title"] == "Before" and removed["change"] == "delete"
    for field, value in (
        ("identity", (8, 9)),
        ("receipt_id", 6),
        ("version", 7),
        ("destination", "Other"),
        ("grant", "grant-2"),
        ("snapshot", {**snapshot(), "etag": "v2"}),
    ):
        _, changed = preview_change(update, **{**args, field: value})
        with pytest.raises(PlannerConflict):
            _verify(result["confirmation"], changed, 600)
    with pytest.raises(PlannerConflict):
        _verify(removed["confirmation"], fingerprint, 600)
