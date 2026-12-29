from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services.task_contact_evidence import ContactEvidenceUnavailable, collect_contact_evidence


def _fixture():
    run = SimpleNamespace(
        tenant_id=1,
        principal_id=2,
        task_id=3,
        id=4,
        revision=5,
        result={"steps": {"read": {"status": "done", "count": 1}}},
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
        "correspondence_accounts": {"read": [{"id": 6, "pin": "a" * 64, "history_pin": "b" * 64}]},
    }
    return run, snapshot


def _collect(run, snapshot, rows=((6, 7, 9),), names=("read",)):
    run.result["steps"]["read"]["count"] = len(rows)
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


@pytest.mark.parametrize(
    "mode", ["wrong_producer", "not_done", "all_connected", "missing_pin", "missing_history_pin", "vk"]
)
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
    elif mode == "missing_history_pin":
        snapshot["correspondence_accounts"]["read"][0].pop("history_pin")
    else:
        snapshot["correspondence_accounts"]["read"][0]["vk_history_grant"] = 12
    with pytest.raises(ContactEvidenceUnavailable):
        _collect(run, snapshot, names=names)


GRANT = "12345678-1234-4234-8234-123456789abc"
OTHER_GRANT = "12345678-1234-4234-8234-123456789abd"


def _resolved(**updates):
    return {
        "grant_id": GRANT,
        "message_id": 7,
        "connection_id": 6,
        "account_pin": "a" * 64,
        "history_pin": "b" * 64,
        **updates,
    }


def test_grant_selection_never_infers_or_reuses_authority():
    import asyncio
    from unittest.mock import AsyncMock

    from app.services.task_contact_evidence import select_contact_grants

    run, snapshot = _fixture()
    evidence = _collect(run, snapshot, rows=((6, 7, 9), (6, 8, 10)))
    resolver = AsyncMock(return_value=_resolved(message_id=8))
    session = object()
    (selected,) = asyncio.run(
        select_contact_grants(
            session, evidence=evidence, refs=[GRANT], resolve_grant=resolver, tenant_id=1, principal_id=2
        )
    )
    assert selected.evidence.message_id == 8
    assert selected.grant_id == GRANT
    resolver.assert_awaited_once_with(session, grant_id=GRANT, expected_workspace_id=1, expected_principal_id=2)


@pytest.mark.parametrize(
    "refs",
    [[], [13], [True], [{"message_id": 7, "grant_id": GRANT}], [GRANT, GRANT], ["not-a-uuid"], [GRANT.upper()]],
)
def test_grant_selection_refuses_unbound_or_ambiguous_choices(refs):
    from app.services.task_contact_evidence import validate_contact_grant_refs

    with pytest.raises(ContactEvidenceUnavailable):
        validate_contact_grant_refs(refs)


def test_checkpoint_count_must_match_completed_read():
    run, snapshot = _fixture()
    with pytest.raises(ContactEvidenceUnavailable):
        collect_contact_evidence(
            run=run, snapshot=snapshot, step_name="adopt", producer_names=("read",), outputs=(((6, 7, 9), (6, 8, 9)),)
        )


def test_writer_receives_exact_bound_authority_and_no_result_ids():
    import asyncio
    from unittest.mock import AsyncMock

    from app.services.task_contact_evidence import apply_selected_contact_grants

    run, snapshot = _fixture()
    evidence = _collect(run, snapshot)
    resolver = AsyncMock(return_value=_resolved())
    writer = AsyncMock(return_value={"status": "applied", "grant_id": GRANT, "contact_id": 999})
    session = object()
    arguments = {
        "evidence": evidence,
        "refs": [GRANT],
        "resolve_grant": resolver,
        "apply_grant": writer,
        "tenant_id": 1,
        "principal_id": 2,
    }
    assert asyncio.run(apply_selected_contact_grants(session, **arguments)) == 1
    assert writer.await_args.args == (session,)
    kwargs = writer.await_args.kwargs
    assert kwargs == {
        "grant_id": GRANT,
        "expected_workspace_id": 1,
        "expected_connection_id": 6,
        "expected_message_id": 7,
        "expected_account_pin": "a" * 64,
        "expected_history_pin": "b" * 64,
        "expected_principal_id": 2,
        "task_id": 3,
        "run_id": 4,
        "revision": 5,
        "step_name": "adopt",
        "idempotency_key": kwargs["idempotency_key"],
    }
    writer.return_value = {"status": "already_applied", "grant_id": GRANT, "contact_id": 999}
    assert asyncio.run(apply_selected_contact_grants(session, **arguments)) == 1
    assert writer.await_args.kwargs == kwargs


@pytest.mark.parametrize(
    "updates",
    [
        {"grant_id": OTHER_GRANT},
        {"message_id": 8},
        {"connection_id": 8},
        {"account_pin": "c" * 64},
        {"history_pin": "c" * 64},
    ],
)
def test_mismatched_resolver_never_calls_writer(updates):
    import asyncio
    from unittest.mock import AsyncMock

    from app.services.task_contact_evidence import apply_selected_contact_grants

    run, snapshot = _fixture()
    writer = AsyncMock()
    with pytest.raises(ContactEvidenceUnavailable):
        asyncio.run(
            apply_selected_contact_grants(
                object(),
                evidence=_collect(run, snapshot),
                refs=[GRANT],
                resolve_grant=AsyncMock(return_value=_resolved(**updates)),
                apply_grant=writer,
                tenant_id=1,
                principal_id=2,
            )
        )
    writer.assert_not_awaited()


def test_unavailable_writer_refuses():
    import asyncio
    from unittest.mock import AsyncMock

    from app.services.task_contact_evidence import apply_selected_contact_grants

    run, snapshot = _fixture()
    writer = AsyncMock(return_value={"status": "unavailable", "grant_id": GRANT})
    with pytest.raises(ContactEvidenceUnavailable):
        asyncio.run(
            apply_selected_contact_grants(
                object(),
                evidence=_collect(run, snapshot),
                refs=[GRANT],
                resolve_grant=AsyncMock(return_value=_resolved()),
                apply_grant=writer,
                tenant_id=1,
                principal_id=2,
            )
        )
    writer.assert_awaited_once()


def test_ambiguous_writer_status_cannot_claim_success_even_with_private_reference():
    import asyncio
    from unittest.mock import AsyncMock

    from app.services.task_contact_evidence import apply_selected_contact_grants

    run, snapshot = _fixture()
    writer = AsyncMock(return_value={"status": "review_required", "grant_id": GRANT, "private_ref": "secret"})
    with pytest.raises(ContactEvidenceUnavailable, match="^contact_evidence_unavailable$"):
        asyncio.run(
            apply_selected_contact_grants(
                object(),
                evidence=_collect(run, snapshot),
                refs=[GRANT],
                resolve_grant=AsyncMock(return_value=_resolved()),
                apply_grant=writer,
                tenant_id=1,
                principal_id=2,
            )
        )
    writer.assert_awaited_once()


def test_second_writer_refusal_escapes_the_atomic_caller():
    import asyncio
    from unittest.mock import AsyncMock

    from app.services.task_contact_evidence import apply_selected_contact_grants

    run, snapshot = _fixture()
    resolver = AsyncMock(side_effect=[_resolved(), _resolved(grant_id=OTHER_GRANT, message_id=8)])
    writer = AsyncMock(
        side_effect=[
            {"status": "applied", "grant_id": GRANT},
            {"status": "review_required", "grant_id": OTHER_GRANT},
        ]
    )
    with pytest.raises(ContactEvidenceUnavailable, match="^contact_evidence_unavailable$"):
        asyncio.run(
            apply_selected_contact_grants(
                object(),
                evidence=_collect(run, snapshot, rows=((6, 7, 9), (6, 8, 10))),
                refs=[GRANT, OTHER_GRANT],
                resolve_grant=resolver,
                apply_grant=writer,
                tenant_id=1,
                principal_id=2,
            )
        )
    assert resolver.await_count == writer.await_count == 2
