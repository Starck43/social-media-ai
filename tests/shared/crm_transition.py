"""Test-only ledger composition. Never installed as a runtime handler or registered for live use."""

from dataclasses import dataclass
from hashlib import sha256

from app.integrations.external_tasks.bitrix24 import Bitrix24FixtureAdapter
from app.integrations.external_tasks.contract import (
    ExternalTaskError,
    ProviderConflict,
    ProviderUnavailable,
    TransitionOutcome,
)
from app.integrations.external_tasks.transitions import (
    TRANSITION_CAPABILITY,
    reconcile_from_upstream,
    upstream_transition_preview,
)


@dataclass(frozen=True)
class Scope:
    tenant_id: int
    connection_id: int
    owner_id: int
    consent: bool = False
    enabled: bool = False
    killed: bool = False


class FixtureFlow:
    """One explicit preview. The fixture sandbox is a test seam, not a way to release an adapter."""

    def __init__(self, adapter, ledger, resolve_scope):
        if type(adapter) is not Bitrix24FixtureAdapter:
            raise TypeError("fixture_only")
        self.adapter = adapter
        self.ledger = ledger
        self.resolve_scope = resolve_scope
        self.previewed = None

    async def _authorize(self, ref, *, write=False):
        a = self.adapter
        scope = await self.resolve_scope()
        if (
            scope is None
            or (scope.tenant_id, scope.connection_id, scope.owner_id) != (a.tenant_id, a.connection_id, a.actor_id)
            or ref.connection_id != a.connection_id
            or not a.capabilities.fixture_only
            or a.capabilities.released
            or a.evidence != "fixture"
        ):
            raise ProviderUnavailable()
        if write and (not scope.enabled or scope.killed or not scope.consent):
            raise ExternalTaskError("fixture_write_denied")
        return a.gate(ref, actor_id=scope.owner_id, consent=scope.consent)

    async def visible(self, ref):
        try:
            await self._authorize(ref)
            return (await self.adapter.get_task(ref)).summary
        except ProviderUnavailable:
            return None

    async def preview(self, ref, code, seen_token):
        gate = await self._authorize(ref, write=True)
        detail = await self.adapter.get_task(ref)
        if not seen_token or seen_token != detail.summary.conflict_token:
            raise ProviderConflict()
        option = next(
            (x for x in detail.offered_transitions if x.code == code and x.code in gate.actor_transition_codes), None
        )
        if not gate.write_consent or not option:
            raise ExternalTaskError("fixture_transition_denied")
        payload = dict(upstream_transition_preview(detail, option), evidence="fixture")
        key = sha256(f"{ref.key}:{code}:{seen_token}".encode()).hexdigest()
        row = await self.ledger.preview_command(
            capability=TRANSITION_CAPABILITY,
            connection_id=ref.connection_id,
            target_refs=[ref.key],
            payload=payload,
            idempotency_key="fixture:" + key,
            preview_snapshot={"summary": "Fixture transition", "targets_count": 1, "evidence": "fixture"},
        )
        if row["state"] != "previewed":
            raise ExternalTaskError("fixture_replay")
        self.previewed = (ref, row["id"], row["payload_hash"], payload.copy())
        return row

    async def _bound(self, state):
        ref, identifier, digest, _ = self.previewed
        row = await self.ledger.get_command(identifier)
        a = self.adapter
        if (
            row["tenant_id"] != a.tenant_id
            or row["connection_id"] != a.connection_id
            or row["actor_user_id"] != a.actor_id
            or row["capability"] != TRANSITION_CAPABILITY
            or row["payload_hash"] != digest
            or row["target_refs"] != [ref.key]
            or row["state"] != state
            or (state != "previewed" and row["approved_user_id"] != a.actor_id)
        ):
            raise ExternalTaskError("fixture_command_mismatch")
        return row

    async def approve(self, expected_hash):
        ref, identifier, digest, _ = self.previewed
        await self._authorize(ref, write=True)
        await self._bound("previewed")
        if expected_hash != digest:
            raise ExternalTaskError("fixture_hash_mismatch")
        return await self.ledger.approve_command(identifier, expected_payload_hash=expected_hash)

    async def execute(self):
        ref, identifier, digest, payload = self.previewed
        await self._bound("approved")
        await self._authorize(ref, write=True)

        async def dispatch(cmd, targets):
            gate = await self._authorize(ref, write=True)
            a = self.adapter
            if (
                cmd.id != identifier
                or cmd.tenant_id != a.tenant_id
                or cmd.actor_user_id != a.actor_id
                or cmd.approved_user_id != a.actor_id
                or cmd.connection_id != a.connection_id
                or cmd.payload_hash != digest
                or cmd.payload != payload
                or len(targets) != 1
                or targets[0].target_ref != ref.key
                or not gate.write_consent
                or payload["transition"] not in gate.actor_transition_codes
            ):
                raise ExternalTaskError("fixture_command_mismatch")
            result = await a.transition(
                ref,
                payload["transition"],
                conflict_token=payload["conflict_token"],
                idempotency_key=targets[0].target_idempotency_key,
            )
            if result.outcome in (TransitionOutcome.UNKNOWN, TransitionOutcome.PENDING):
                raise TimeoutError("fixture_unconfirmed")
            if result.outcome is TransitionOutcome.CONFLICT:
                raise ProviderConflict()
            if result.outcome is not TransitionOutcome.SUCCEEDED:
                raise ExternalTaskError("fixture_rejected")
            return {ref.key: result.receipt}

        return await self.ledger.execute_command(identifier, adapter=dispatch)

    async def reconcile(self):
        ref, identifier, _, payload = self.previewed
        await self._authorize(ref)
        row = await self._bound("unknown")
        state = await reconcile_from_upstream(self.adapter, ref, payload=payload)
        # An accepted but still pending operation can land later; unchanged is not terminal proof.
        if state == "failed" and self.adapter.attempts[-1].outcome is TransitionOutcome.PENDING:
            return row
        if state == "unknown":
            return row
        return await self.ledger.reconcile_unknown(
            identifier, resolved_state=state, provider_receipts={ref.key: "fixture:verified"}
        )
