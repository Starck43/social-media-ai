"""Actor-authorized transitions, previews and ledger wiring for external tasks (P22-T11).

A read-only connection stays read-only until explicit write consent AND a released adapter exist. Provider
timeouts and pending acknowledgements enter the command ledger as ``unknown`` and are settled only by reading
the upstream state (:func:`reconcile_from_upstream`); there is never an automatic resend.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Callable, Literal

from .contract import (
    ExternalTaskAdapter,
    ExternalTaskDetail,
    ExternalTaskError,
    ExternalTaskRef,
    ProviderConflict,
    TransitionOption,
    TransitionOutcome,
)

TRANSITION_CAPABILITY = "external_task.transition.v1"


@dataclass(frozen=True)
class WriteGate:
    """Resolved by the caller from connection consent, adapter release and the actor's upstream rights."""

    write_consent: bool = False
    actor_transition_codes: frozenset[str] = frozenset()


def authorized_transitions(
    adapter: ExternalTaskAdapter, detail: ExternalTaskDetail, gate: WriteGate
) -> tuple[TransitionOption, ...]:
    """Expose only transitions that the provider offers AND this actor may perform on a released adapter."""
    caps = adapter.capabilities
    if not (gate.write_consent and caps.transition and caps.released and not caps.fixture_only):
        return ()
    return tuple(t for t in detail.offered_transitions if t.code in gate.actor_transition_codes)


def upstream_transition_preview(detail: ExternalTaskDetail, option: TransitionOption) -> dict[str, Any]:
    """Ledger payload for an upstream write; bound to the conflict token that the user saw."""
    summary = detail.summary
    return {
        "effect": "upstream_transition",
        "external_ref": summary.ref.key,
        "connection_id": summary.ref.connection_id,
        "transition": option.code,
        "from_status": summary.status,
        "to_status": option.to_status,
        "conflict_token": summary.conflict_token,
        "writes_upstream": True,
    }


def local_followup_preview(ref: ExternalTaskRef, title: str) -> dict[str, Any]:
    """A local follow-up links to the upstream item but never mirrors or changes it."""
    return {
        "effect": "local_followup",
        "external_ref": ref.key,
        "connection_id": ref.connection_id,
        "title": title,
        "writes_upstream": False,
    }


def parse_target_ref(target_ref: str) -> ExternalTaskRef:
    """Parse ``external:{connection_id}:{external_id}``; the external id may itself contain colons."""
    parts = str(target_ref).split(":", 2)
    if len(parts) != 3 or parts[0] != "external" or not parts[1].isdigit():
        raise ExternalTaskError("target_ref_invalid")
    try:
        return ExternalTaskRef(int(parts[1]), parts[2])
    except ValueError as exc:
        raise ExternalTaskError("target_ref_invalid") from exc


def _check_write_permitted(adapter: ExternalTaskAdapter, gate: WriteGate, transition_code: str) -> None:
    caps = adapter.capabilities
    if not (gate.write_consent and caps.transition and caps.released and not caps.fixture_only):
        raise ExternalTaskError("write_not_permitted")
    if transition_code not in gate.actor_transition_codes:
        raise ExternalTaskError("transition_not_permitted")


GateResolver = Callable[[Any], WriteGate]


def ledger_adapter(adapter: ExternalTaskAdapter, resolve_gate: GateResolver):
    """Build the ``AdapterCallable`` for ``BusinessCommandLedger.execute_command``.

    ``resolve_gate(cmd)`` is called at EXECUTION time (consent withdrawn after the preview stops the write).
    Every target is validated against the payload before the adapter is touched; any refusal raises and the
    ledger records ``failed`` with zero upstream writes.
    Succeeded -> receipt. Conflict/rejected -> exception (``failed``).
    Pending/unknown/timeout -> ``TimeoutError`` (``unknown``, reconcile before any resend).
    """

    async def _call(cmd, targets) -> dict[str, str]:
        payload = dict(cmd.payload)
        code = str(payload.get("transition", ""))
        _check_write_permitted(adapter, resolve_gate(cmd), code)
        parsed = []
        for target in targets:
            ref = parse_target_ref(target.target_ref)
            if ref.key != payload.get("external_ref") or ref.connection_id != payload.get("connection_id"):
                raise ExternalTaskError("target_payload_mismatch")
            parsed.append((target, ref))
        receipts: dict[str, str] = {}
        for target, ref in parsed:
            result = await adapter.transition(
                ref, code, conflict_token=payload.get("conflict_token"), idempotency_key=f"{cmd.id}:{target.id}"
            )
            if result.outcome is TransitionOutcome.SUCCEEDED:
                receipts[target.target_ref] = result.receipt or f"external:{cmd.id}:{target.id}"
            elif result.outcome is TransitionOutcome.CONFLICT:
                raise ProviderConflict()
            elif result.outcome is TransitionOutcome.REJECTED:
                raise ExternalTaskError("transition_rejected")
            else:
                raise asyncio.TimeoutError("upstream acknowledgement not confirmed")
        return receipts

    return _call


async def reconcile_from_upstream(
    adapter: ExternalTaskAdapter, ref: ExternalTaskRef, *, payload: dict[str, Any]
) -> Literal["succeeded", "failed", "unknown"]:
    """Settle an unknown outcome by reading the provider; ``unknown`` stays unknown when evidence is ambiguous."""
    try:
        detail = await adapter.get_task(ref)
    except ExternalTaskError:
        return "unknown"
    current = detail.summary
    if current.status == payload.get("to_status") and current.conflict_token != payload.get("conflict_token"):
        return "succeeded"
    if current.status == payload.get("from_status") and current.conflict_token == payload.get("conflict_token"):
        return "failed"  # provider state is untouched: the write did not land
    return "unknown"
