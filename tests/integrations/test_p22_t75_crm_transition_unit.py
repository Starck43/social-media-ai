"""DB-exempt, offline R3 contract replay; the separate PG lane owns persistence evidence."""

import socket
from asyncio import run
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.integrations.external_tasks.bitrix24 import Bitrix24FixtureAdapter
from app.integrations.external_tasks.contract import (
    ExternalTaskAdapter,
    ExternalTaskError,
    ExternalTaskRef,
    ProviderConflict,
    ProviderUnavailable,
    TransitionOutcome,
)
from app.integrations.external_tasks.transitions import TRANSITION_CAPABILITY, authorized_transitions, ledger_adapter
from tests.shared.crm_transition import FixtureFlow, Scope

REF = ExternalTaskRef(3, "7")
GRANT = Scope(1, 3, 2, consent=True, enabled=True)


class MemoryLedger:
    """Single-command double. Not evidence of real command admission or durable state."""

    row = None

    async def preview_command(self, **values):
        self.row = dict(
            values,
            id=41,
            tenant_id=1,
            actor_user_id=2,
            approved_user_id=None,
            payload_hash="approved-digest",
            state="previewed",
        )
        return self.row.copy()

    async def get_command(self, identifier):
        assert identifier == 41
        return self.row.copy()

    async def approve_command(self, identifier, *, expected_payload_hash):
        assert identifier == 41 and expected_payload_hash == self.row["payload_hash"]
        self.row.update(state="approved", approved_user_id=2)
        return self.row.copy()

    async def execute_command(self, identifier, *, adapter):
        assert identifier == 41 and self.row["state"] == "approved"
        target = SimpleNamespace(target_ref=REF.key, target_idempotency_key="41:1")
        try:
            receipts = await adapter(SimpleNamespace(**self.row), [target])
        except TimeoutError:
            self.row["state"] = "unknown"
        except ExternalTaskError:
            self.row["state"] = "failed"
        else:
            assert receipts == {REF.key: "fixture:" + REF.key}
            self.row["state"] = "succeeded"
        return self.row.copy()

    async def reconcile_unknown(self, identifier, *, resolved_state, provider_receipts):
        assert identifier == 41 and self.row["state"] == "unknown"
        assert provider_receipts == {REF.key: "fixture:verified"}
        self.row["state"] = resolved_state
        return self.row.copy()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("fixture must not use a network")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)


def flow(outcome=TransitionOutcome.SUCCEEDED):
    return FixtureFlow(Bitrix24FixtureAdapter(1, 3, 2, outcome=outcome), MemoryLedger(), AsyncMock(return_value=GRANT))


def test_fixture_never_passes_real_release_gate():
    a = flow().adapter
    assert isinstance(a, ExternalTaskAdapter)
    assert a.capabilities.fixture_only and not a.capabilities.released and a.evidence == "fixture"
    page = run(a.list_tasks(3, limit=1))
    assert page.items[0].ref == REF and run(a.list_tasks(3, cursor=page.next_cursor)).items[0].ref.external_id == "8"
    gate = a.gate(REF, actor_id=2, consent=True)
    assert gate.actor_transition_codes == {"close"}
    assert not authorized_transitions(a, run(a.get_task(REF)), gate)
    with pytest.raises(ExternalTaskError, match="write_not_permitted"):
        run(ledger_adapter(a, lambda _: gate)(SimpleNamespace(payload={"transition": "close"}), []))
    assert not a.attempts


@pytest.mark.parametrize(
    "outcome,state",
    [
        (TransitionOutcome.SUCCEEDED, "succeeded"),
        (TransitionOutcome.REJECTED, "failed"),
        (TransitionOutcome.CONFLICT, "failed"),
        (TransitionOutcome.UNKNOWN, "unknown"),
        (TransitionOutcome.PENDING, "unknown"),
    ],
)
def test_one_confirmed_attempt_and_read_only_reconciliation(outcome, state):
    f = flow(outcome)
    summary = run(f.visible(REF))
    row = run(f.preview(REF, "close", summary.conflict_token))
    assert row["capability"] == TRANSITION_CAPABILITY and row["target_refs"] == [REF.key]
    assert row["payload"] == dict(
        evidence="fixture",
        effect="upstream_transition",
        external_ref=REF.key,
        connection_id=3,
        transition="close",
        from_status="open",
        to_status="done",
        conflict_token="v1",
        writes_upstream=True,
    )
    assert summary.title not in repr(row)
    assert row["preview_snapshot"]["evidence"] == "fixture"
    with pytest.raises(ExternalTaskError):
        run(f.execute())
    with pytest.raises(ExternalTaskError):
        run(f.approve("different"))
    assert not f.adapter.attempts
    run(f.approve(row["payload_hash"]))
    assert run(f.execute())["state"] == state
    with pytest.raises(ExternalTaskError):
        run(f.execute())
    if outcome is TransitionOutcome.PENDING:
        assert run(f.reconcile())["state"] == "unknown"
    if outcome is TransitionOutcome.UNKNOWN:
        reads = f.adapter.reads
        f.resolve_scope.return_value = None
        assert run(f.visible(REF)) is None
        with pytest.raises(ProviderUnavailable):
            run(f.reconcile())
        f.resolve_scope.return_value = GRANT
        assert run(f.reconcile())["state"] == "succeeded"
        assert f.adapter.reads == reads + 1
    assert len(f.adapter.attempts) == 1 and f.adapter.attempts[0].outcome is outcome
    assert run(f.visible(REF)).status == (
        "done" if outcome in (TransitionOutcome.SUCCEEDED, TransitionOutcome.UNKNOWN) else "open"
    )


@pytest.mark.parametrize(
    "scope",
    [
        None,
        replace(GRANT, tenant_id=9),
        replace(GRANT, owner_id=9),
        replace(GRANT, connection_id=9),
        replace(GRANT, enabled=False),
        replace(GRANT, consent=False),
        replace(GRANT, killed=True),
    ],
)
def test_fresh_scope_and_consent_at_each_boundary(scope):
    f = flow()
    f.resolve_scope.return_value = scope
    with pytest.raises(ExternalTaskError):
        run(f.preview(REF, "close", "v1"))
    assert f.ledger.row is None
    f.resolve_scope.return_value = GRANT
    row = run(f.preview(REF, "close", "v1"))
    f.resolve_scope.return_value = scope
    with pytest.raises(ExternalTaskError):
        run(f.approve(row["payload_hash"]))
    f.resolve_scope.return_value = GRANT
    run(f.approve(row["payload_hash"]))
    f.resolve_scope.return_value = scope
    with pytest.raises(ExternalTaskError):
        run(f.execute())
    assert not f.adapter.attempts
    if scope is None:
        assert run(f.visible(REF)) is None


def test_stale_preview_and_wrong_actor_or_item_are_not_writes():
    f = flow()
    with pytest.raises(ProviderConflict):
        run(f.preview(REF, "close", "v0"))
    with pytest.raises(ExternalTaskError):
        run(f.preview(ExternalTaskRef(3, "8"), "close", "v1"))
    with pytest.raises(ProviderUnavailable):
        run(f.preview(ExternalTaskRef(9, "7"), "close", "v1"))
    assert not f.adapter.gate(REF, actor_id=99, consent=True).actor_transition_codes
    row = run(f.preview(REF, "close", "v1"))
    run(f.approve(row["payload_hash"]))
    f.ledger.row["approved_user_id"] = 99
    with pytest.raises(ExternalTaskError):
        run(f.execute())
    assert not f.adapter.attempts


@pytest.mark.parametrize("unassign", [False, True])
def test_upstream_change_between_approval_and_dispatch(unassign):
    f = flow()
    row = run(f.preview(REF, "close", "v1"))
    run(f.approve(row["payload_hash"]))
    f.adapter.simulate_edit(REF, unassign=unassign)
    assert run(f.execute())["state"] == "failed"
    if unassign:
        assert not f.adapter.attempts
    else:
        assert [x.outcome for x in f.adapter.attempts] == [TransitionOutcome.CONFLICT]
    assert run(f.visible(REF)).status == "open"
