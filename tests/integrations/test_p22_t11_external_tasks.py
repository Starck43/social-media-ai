"""P22-T11 contract tests for provider-backed tasks. Fixture-only evidence: no real provider is called.

``ReleasedDouble`` is a test double that *declares itself* a released, non-fixture adapter so the legitimate
write path can be exercised; it is not a provider and proves nothing about one.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.integrations.external_tasks.contract import (
    AdapterCapabilities,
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
    parse_target_ref,
    reconcile_from_upstream,
    upstream_transition_preview,
)
from app.services.commands.registry import canonical_payload_hash, get_capability

GOOD = WriteGate(write_consent=True, actor_transition_codes=frozenset({"close"}))


class ReleasedDouble(FixtureAdapter):
    def __init__(self, mode: FixtureMode, tasks=None):
        super().__init__(mode, tasks, released=True)
        self.capabilities = AdapterCapabilities(transition=True, released=True, fixture_only=False)


def run(coro):
    return asyncio.run(coro)


def _cmd(payload, ref_key):
    return SimpleNamespace(id=5, payload=payload), [SimpleNamespace(id=9, target_ref=ref_key)]


def _payload(adapter, ref):
    detail = run(adapter.get_task(ref))
    return upstream_transition_preview(detail, detail.offered_transitions[0])


def _exec(adapter, payload, ref_key, gate=GOOD):
    cmd, targets = _cmd(payload, ref_key)
    return run(ledger_adapter(adapter, lambda _cmd: gate)(cmd, targets))


def test_equal_external_ids_on_two_connections_are_distinct():
    a, b = ExternalTaskRef(1, "7"), ExternalTaskRef(2, "7")
    assert a != b and a.key != b.key
    with pytest.raises(ValueError):
        ExternalTaskRef(0, "7")
    with pytest.raises(ValueError):
        ExternalTaskRef(1, " ")


def test_external_id_is_canonical_for_eq_hash_key_and_lookup():
    a, b = ExternalTaskRef(1, "7"), ExternalTaskRef(1, " 7 ")
    assert a == b and hash(a) == hash(b) and a.key == b.key == "external:1:7" and b.external_id == "7"
    adapter = FixtureAdapter(FixtureMode.READ_ONLY)
    assert run(adapter.get_task(b)).summary.ref == a


def test_parse_target_ref_keeps_colons_and_rejects_foreign_prefix():
    assert parse_target_ref("external:1:a:b") == ExternalTaskRef(1, "a:b")
    for bad in ("triage:1:7", "external:x:7", "external:1", "external:1:", "external::7", "7"):
        with pytest.raises(ExternalTaskError):
            parse_target_ref(bad)


def test_list_cursor_and_unavailable_state():
    adapter = FixtureAdapter(FixtureMode.READ_ONLY, {1: {"1": "x", "2": "x", "3": "x"}})
    assert isinstance(adapter, ExternalTaskAdapter)
    first = run(adapter.list_tasks(1, limit=2))
    assert [i.ref.external_id for i in first.items] == ["1", "2"] and first.next_cursor == "2"
    last = run(adapter.list_tasks(1, cursor=first.next_cursor, limit=2))
    assert [i.ref.external_id for i in last.items] == ["3"] and last.next_cursor is None
    down = run(FixtureAdapter(FixtureMode.UNAVAILABLE).list_tasks(1))
    assert down.availability is SourceAvailability.UNAVAILABLE and down.items == ()


def test_display_gate_needs_consent_release_non_fixture_and_actor_right():
    ref = ExternalTaskRef(1, "7")
    for adapter in (FixtureAdapter(FixtureMode.READ_ONLY), FixtureAdapter(FixtureMode.SUCCEEDS, released=True)):
        assert authorized_transitions(adapter, run(adapter.get_task(ref)), GOOD) == ()
    adapter = ReleasedDouble(FixtureMode.SUCCEEDS)
    detail = run(adapter.get_task(ref))
    assert [t.code for t in authorized_transitions(adapter, detail, GOOD)] == ["close"]
    assert authorized_transitions(adapter, detail, WriteGate(False, frozenset({"close"}))) == ()
    assert authorized_transitions(adapter, detail, WriteGate(True, frozenset())) == ()


def test_local_followup_and_upstream_transition_have_distinct_previews():
    adapter = FixtureAdapter(FixtureMode.SUCCEEDS)
    ref = ExternalTaskRef(1, "7")
    up = _payload(adapter, ref)
    local = local_followup_preview(ref, "Call back")
    assert up["writes_upstream"] is True and local["writes_upstream"] is False
    assert up["effect"] != local["effect"] and up["conflict_token"] == "v1"


def test_capability_is_registered_and_hash_binds_conflict_token():
    assert get_capability(TRANSITION_CAPABILITY).code == TRANSITION_CAPABILITY
    payload = _payload(FixtureAdapter(FixtureMode.SUCCEEDS), ExternalTaskRef(1, "7"))
    stale = dict(payload, conflict_token="v0")
    refs = ["external:1:7"]
    assert canonical_payload_hash(TRANSITION_CAPABILITY, refs, payload) != canonical_payload_hash(
        TRANSITION_CAPABILITY, refs, stale
    )


def test_success_through_ledger_adapter_with_released_double():
    ref = ExternalTaskRef(1, "7")
    adapter = ReleasedDouble(FixtureMode.SUCCEEDS)
    receipts = _exec(adapter, _payload(adapter, ref), ref.key)
    assert receipts[ref.key].startswith("fixture:") and adapter.writes == [(ref, "close")]


def test_external_id_with_colons_writes_to_the_exact_object():
    ref = ExternalTaskRef(1, "a:b")
    adapter = ReleasedDouble(FixtureMode.SUCCEEDS, {1: {"a:b": "open", "b": "open"}})
    _exec(adapter, _payload(adapter, ref), ref.key)
    assert adapter.writes == [(ref, "close")]


def test_connection_or_ref_mismatch_is_refused_before_any_write():
    ref = ExternalTaskRef(1, "7")
    adapter = ReleasedDouble(FixtureMode.SUCCEEDS, {1: {"7": "open"}, 2: {"7": "open"}})
    payload = _payload(adapter, ref)
    for bad_payload, key in (
        (dict(payload, connection_id=2), ref.key),
        (dict(payload, external_ref="external:2:7"), ref.key),
        (payload, "external:2:7"),
        (payload, "triage:1:7"),
    ):
        with pytest.raises(ExternalTaskError):
            _exec(adapter, bad_payload, key)
    assert adapter.writes == []


def test_execution_time_gate_refuses_read_only_fixture_only_and_withdrawn_consent():
    ref = ExternalTaskRef(1, "7")
    cases = (
        (FixtureAdapter(FixtureMode.READ_ONLY), GOOD),  # read-only adapter
        (FixtureAdapter(FixtureMode.SUCCEEDS, released=True), GOOD),  # fixture-only, never a released provider
        (ReleasedDouble(FixtureMode.SUCCEEDS), WriteGate(False, frozenset({"close"}))),  # consent withdrawn
        (ReleasedDouble(FixtureMode.SUCCEEDS), WriteGate(True, frozenset({"reopen"}))),  # actor lacks this code
    )
    for adapter, gate in cases:
        with pytest.raises(ExternalTaskError):
            _exec(adapter, _payload(adapter, ref), ref.key, gate)
        assert adapter.writes == []


def test_fixture_read_only_transition_itself_refuses():
    adapter = FixtureAdapter(FixtureMode.READ_ONLY)
    with pytest.raises(ExternalTaskError):
        run(adapter.transition(ExternalTaskRef(1, "7"), "close", conflict_token="v1", idempotency_key="k"))
    assert adapter.writes == []


def test_stale_state_is_a_conflict_not_success():
    ref = ExternalTaskRef(1, "7")
    adapter = ReleasedDouble(FixtureMode.SUCCEEDS)
    with pytest.raises(ProviderConflict):
        _exec(adapter, dict(_payload(adapter, ref), conflict_token="v0"), ref.key)
    assert adapter.writes == []


@pytest.mark.parametrize("mode", [FixtureMode.PENDING, FixtureMode.UNKNOWN])
def test_pending_and_lost_ack_enter_unknown_never_success(mode):
    ref = ExternalTaskRef(1, "7")
    adapter = ReleasedDouble(mode)
    with pytest.raises(asyncio.TimeoutError):
        _exec(adapter, _payload(adapter, ref), ref.key)


def test_reconcile_reads_upstream_before_any_resend():
    ref = ExternalTaskRef(1, "7")
    landed = ReleasedDouble(FixtureMode.UNKNOWN)
    payload = _payload(landed, ref)
    with pytest.raises(asyncio.TimeoutError):
        _exec(landed, payload, ref.key)
    assert run(reconcile_from_upstream(landed, ref, payload=payload)) == "succeeded"
    assert len(landed.writes) == 1  # reconciliation never wrote again

    lost = ReleasedDouble(FixtureMode.PENDING)
    payload = _payload(lost, ref)
    assert run(reconcile_from_upstream(lost, ref, payload=payload)) == "failed"

    down = FixtureAdapter(FixtureMode.UNAVAILABLE)
    assert run(reconcile_from_upstream(down, ref, payload=payload)) == "unknown"


def test_error_codes_are_value_safe():
    assert ExternalTaskError("x").code == "x"
