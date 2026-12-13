"""P22-T11 contract tests for provider-backed tasks. Fixture-only evidence: no real provider is called."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.integrations.external_tasks.contract import (
    ExternalTaskAdapter,
    ExternalTaskError,
    ExternalTaskRef,
    ProviderConflict,
    SourceAvailability,
)
from app.integrations.external_tasks.fixtures import FixtureAdapter, FixtureMode
from app.integrations.external_tasks.transitions import (
    TRANSITION_CAPABILITY,
    WriteGate,
    authorized_transitions,
    ledger_adapter,
    local_followup_preview,
    reconcile_from_upstream,
    upstream_transition_preview,
)
from app.services.commands.registry import canonical_payload_hash, get_capability


def run(coro):
    return asyncio.run(coro)


def _cmd(payload, ref):
    return (
        SimpleNamespace(id=5, payload=payload),
        [SimpleNamespace(id=9, target_ref=ref.key)],
    )


def test_equal_external_ids_on_two_connections_are_distinct():
    a, b = ExternalTaskRef(1, "7"), ExternalTaskRef(2, "7")
    assert a != b and a.key != b.key
    with pytest.raises(ValueError):
        ExternalTaskRef(0, "7")
    with pytest.raises(ValueError):
        ExternalTaskRef(1, " ")


def test_list_cursor_and_unavailable_state():
    adapter = FixtureAdapter(FixtureMode.READ_ONLY, {1: {"1": "x", "2": "x", "3": "x"}})
    assert isinstance(adapter, ExternalTaskAdapter)
    first = run(adapter.list_tasks(1, limit=2))
    assert [i.ref.external_id for i in first.items] == ["1", "2"] and first.next_cursor == "2"
    last = run(adapter.list_tasks(1, cursor=first.next_cursor, limit=2))
    assert [i.ref.external_id for i in last.items] == ["3"] and last.next_cursor is None
    down = run(FixtureAdapter(FixtureMode.UNAVAILABLE).list_tasks(1))
    assert down.availability is SourceAvailability.UNAVAILABLE and down.items == ()


def test_read_only_stays_read_only_without_consent_and_release():
    ref = ExternalTaskRef(1, "7")
    gate = WriteGate(write_consent=True, actor_transition_codes=frozenset({"close"}))
    ro = FixtureAdapter(FixtureMode.READ_ONLY)
    assert authorized_transitions(ro, run(ro.get_task(ref)), gate) == ()
    # a fixture is never a released provider adapter, even when it declares write
    wr = FixtureAdapter(FixtureMode.SUCCEEDS, released=True)
    assert authorized_transitions(wr, run(wr.get_task(ref)), gate) == ()


def test_authorized_transitions_need_consent_release_and_actor_right(monkeypatch):
    ref = ExternalTaskRef(1, "7")
    adapter = FixtureAdapter(FixtureMode.SUCCEEDS, released=True)
    monkeypatch.setattr(adapter.capabilities.__class__, "fixture_only", False, raising=False)
    object.__setattr__(adapter.capabilities, "fixture_only", False)
    detail = run(adapter.get_task(ref))
    ok = WriteGate(write_consent=True, actor_transition_codes=frozenset({"close"}))
    assert [t.code for t in authorized_transitions(adapter, detail, ok)] == ["close"]
    assert authorized_transitions(adapter, detail, WriteGate(False, frozenset({"close"}))) == ()
    assert authorized_transitions(adapter, detail, WriteGate(True, frozenset())) == ()


def test_local_followup_and_upstream_transition_have_distinct_previews():
    adapter = FixtureAdapter(FixtureMode.SUCCEEDS)
    ref = ExternalTaskRef(1, "7")
    detail = run(adapter.get_task(ref))
    up = upstream_transition_preview(detail, detail.offered_transitions[0])
    local = local_followup_preview(ref, "Call back")
    assert up["writes_upstream"] is True and local["writes_upstream"] is False
    assert up["effect"] != local["effect"] and up["conflict_token"] == "v1"


def test_capability_is_registered_and_hash_binds_conflict_token():
    assert get_capability(TRANSITION_CAPABILITY).code == TRANSITION_CAPABILITY
    adapter = FixtureAdapter(FixtureMode.SUCCEEDS)
    detail = run(adapter.get_task(ExternalTaskRef(1, "7")))
    payload = upstream_transition_preview(detail, detail.offered_transitions[0])
    stale = dict(payload, conflict_token="v0")
    refs = ["external:1:7"]
    assert canonical_payload_hash(TRANSITION_CAPABILITY, refs, payload) != canonical_payload_hash(
        TRANSITION_CAPABILITY, refs, stale
    )


def _payload(adapter, ref):
    detail = run(adapter.get_task(ref))
    return upstream_transition_preview(detail, detail.offered_transitions[0])


def test_ledger_adapter_success_returns_receipt():
    ref = ExternalTaskRef(1, "7")
    adapter = FixtureAdapter(FixtureMode.SUCCEEDS)
    cmd, targets = _cmd(_payload(adapter, ref), ref)
    receipts = run(ledger_adapter(adapter)(cmd, targets))
    assert receipts[ref.key].startswith("fixture:") and adapter.writes == [(ref, "close")]


def test_stale_state_is_a_conflict_not_success():
    ref = ExternalTaskRef(1, "7")
    adapter = FixtureAdapter(FixtureMode.SUCCEEDS)
    cmd, targets = _cmd(dict(_payload(adapter, ref), conflict_token="v0"), ref)
    with pytest.raises(ProviderConflict):
        run(ledger_adapter(adapter)(cmd, targets))
    assert adapter.writes == []


@pytest.mark.parametrize("mode", [FixtureMode.PENDING, FixtureMode.UNKNOWN])
def test_pending_and_lost_ack_enter_unknown_never_success(mode):
    ref = ExternalTaskRef(1, "7")
    adapter = FixtureAdapter(mode)
    cmd, targets = _cmd(_payload(adapter, ref), ref)
    with pytest.raises(asyncio.TimeoutError):
        run(ledger_adapter(adapter)(cmd, targets))


def test_reconcile_reads_upstream_before_any_resend():
    ref = ExternalTaskRef(1, "7")
    landed = FixtureAdapter(FixtureMode.UNKNOWN)
    payload = _payload(landed, ref)
    with pytest.raises(asyncio.TimeoutError):
        run(ledger_adapter(landed)(*_cmd(payload, ref)))
    assert run(reconcile_from_upstream(landed, ref, payload=payload)) == "succeeded"
    assert len(landed.writes) == 1  # reconciliation never wrote again

    lost = FixtureAdapter(FixtureMode.PENDING)
    payload = _payload(lost, ref)
    assert run(reconcile_from_upstream(lost, ref, payload=payload)) == "failed"

    down = FixtureAdapter(FixtureMode.UNAVAILABLE)
    assert run(reconcile_from_upstream(down, ref, payload=payload)) == "unknown"


def test_error_codes_are_value_safe():
    assert ExternalTaskError("x").code == "x"
