"""Actor-authorized transitions, previews and ledger wiring for external tasks (P22-T11).

A read-only connection stays read-only until explicit write consent AND a released adapter exist. Provider
timeouts and pending acknowledgements enter the command ledger as ``unknown`` and are settled only by reading
the upstream state (:func:`reconcile_from_upstream`); there is never an automatic resend.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Literal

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


def ledger_adapter(adapter: ExternalTaskAdapter):
    """Build the ``AdapterCallable`` for ``BusinessCommandLedger.execute_command``.

    Succeeded -> receipt. Conflict/rejected -> exception (ledger records ``failed``, nothing invented).
    Pending/unknown/timeout -> ``TimeoutError`` (ledger records ``unknown``, reconcile before any resend).
    """

    async def _call(cmd, targets) -> dict[str, str]:
        payload = dict(cmd.payload)
        receipts: dict[str, str] = {}
        for target in targets:
            ref = ExternalTaskRef(int(payload["connection_id"]), target.target_ref.rsplit(":", 1)[-1])
            result = await adapter.transition(
                ref,
                str(payload["transition"]),
                conflict_token=payload.get("conflict_token"),
                idempotency_key=f"{cmd.id}:{target.id}",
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
