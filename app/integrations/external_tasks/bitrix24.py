"""Bitrix24 task contract fixture. No portal, credentials, network or deployment switches.

Only synthetic read fields here; no live transition method or request shape is assumed.
"""

from __future__ import annotations

from dataclasses import dataclass

from .contract import (
    AdapterCapabilities,
    ExternalTaskDetail,
    ExternalTaskError,
    ExternalTaskPage,
    ExternalTaskRef,
    ExternalTaskSummary,
    ProviderUnavailable,
    TransitionOption,
    TransitionOutcome,
    TransitionResult,
)
from .transitions import WriteGate


@dataclass(frozen=True)
class Attempt:
    ref: ExternalTaskRef
    code: str
    outcome: TransitionOutcome
    evidence: str = "fixture"


class Bitrix24FixtureAdapter:
    """One synthetic, scoped installation. Production T11 admission always rejects this adapter."""

    __slots__ = ("tenant_id", "connection_id", "actor_id", "_outcome", "_rows", "attempts", "_results", "reads")
    capabilities = AdapterCapabilities(transition=True, released=False, fixture_only=True)
    evidence = "fixture"

    def __init__(
        self,
        tenant_id: int,
        connection_id: int,
        actor_id: int,
        *,
        outcome: TransitionOutcome = TransitionOutcome.SUCCEEDED,
    ):
        if any(type(x) is not int or x <= 0 for x in (tenant_id, connection_id, actor_id)) or not isinstance(
            outcome, TransitionOutcome
        ):
            raise ExternalTaskError("invalid_fixture")
        self.tenant_id = tenant_id
        self.connection_id = connection_id
        self.actor_id = actor_id
        self._outcome = outcome
        # The second record is readable but has no transition right for this actor.
        self._rows = {
            "7": {
                "ID": "7",
                "TITLE": "Fictional task 7",
                "STATUS": "open",
                "RESPONSIBLE_ID": actor_id,
                "CHANGED_DATE": 1,
            },
            "8": {"ID": "8", "TITLE": "Fictional task 8", "STATUS": "open", "RESPONSIBLE_ID": None, "CHANGED_DATE": 1},
        }
        self.attempts: list[Attempt] = []
        self._results: dict[str, tuple[ExternalTaskRef, str, str | None, TransitionResult]] = {}
        self.reads = 0

    def _row(self, ref):
        if ref.connection_id != self.connection_id or ref.external_id not in self._rows:
            raise ProviderUnavailable()
        return self._rows[ref.external_id]

    def simulate_edit(self, ref, *, unassign=False):
        """A concurrent fixture-side change, not a local command."""
        row = self._row(ref)
        row["CHANGED_DATE"] += 1
        if unassign:
            row["RESPONSIBLE_ID"] = None

    def _summary(self, ref):
        row = self._row(ref)
        return ExternalTaskSummary(ref, row["TITLE"], row["STATUS"], conflict_token=f"v{row['CHANGED_DATE']}")

    def _rights(self, ref, actor_id):
        row = self._row(ref)
        allowed = actor_id == self.actor_id == row["RESPONSIBLE_ID"] and row["STATUS"] == "open"
        return frozenset({"close"}) if allowed else frozenset()

    def gate(self, ref, *, actor_id, consent):
        return WriteGate(consent is True, self._rights(ref, actor_id))

    async def list_tasks(self, connection_id, *, cursor=None, limit=50):
        if type(connection_id) is not int or connection_id != self.connection_id:
            raise ProviderUnavailable()
        if type(limit) is not int or limit <= 0 or cursor not in (None, "8"):
            raise ExternalTaskError("invalid_fixture_page")
        ids = list(self._rows)[int(cursor is not None) :]
        return ExternalTaskPage(
            tuple(self._summary(ExternalTaskRef(connection_id, key)) for key in ids[:limit]),
            ids[limit] if len(ids) > limit else None,
        )

    async def get_task(self, ref):
        self.reads += 1
        summary = self._summary(ref)
        options = (TransitionOption("close", "Close", "done"),) if summary.status == "open" else ()
        return ExternalTaskDetail(summary, options)

    async def transition(self, ref, transition_code, *, conflict_token, idempotency_key):
        row = self._row(ref)
        if not idempotency_key:
            raise ExternalTaskError("missing_command_key")
        previous = self._results.get(idempotency_key)
        if previous:
            if previous[:3] != (ref, transition_code, conflict_token):
                raise ExternalTaskError("fixture_key_reused")
            return previous[3]
        outcome = self._outcome
        if not conflict_token or self._summary(ref).conflict_token != conflict_token:
            outcome = TransitionOutcome.CONFLICT
        elif transition_code not in self._rights(ref, self.actor_id):
            outcome = TransitionOutcome.REJECTED
        self.attempts.append(Attempt(ref, transition_code, outcome))
        if outcome in (TransitionOutcome.SUCCEEDED, TransitionOutcome.UNKNOWN):
            row["STATUS"] = "done"
            row["CHANGED_DATE"] += 1
        result = TransitionResult(outcome)
        if outcome is TransitionOutcome.SUCCEEDED:
            result = TransitionResult(
                outcome, receipt=f"fixture:{ref.key}", new_conflict_token=self._summary(ref).conflict_token
            )
        self._results[idempotency_key] = (ref, transition_code, conflict_token, result)
        return result
