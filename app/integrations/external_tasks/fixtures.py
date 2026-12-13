"""Contract fixture adapter for T13 and tests. Fixture-only evidence: never a real provider, never released."""

from __future__ import annotations

from enum import StrEnum

from .contract import (
    AdapterCapabilities,
    ExternalTaskDetail,
    ExternalTaskError,
    ExternalTaskPage,
    ExternalTaskRef,
    ExternalTaskSummary,
    ProviderUnavailable,
    SourceAvailability,
    TransitionOption,
    TransitionOutcome,
    TransitionResult,
)


class FixtureMode(StrEnum):
    READ_ONLY = "read_only"
    SUCCEEDS = "succeeds"
    PENDING = "pending"
    CONFLICT = "conflict"
    UNKNOWN = "unknown"  # write lands upstream but the acknowledgement is lost
    UNAVAILABLE = "unavailable"


class FixtureAdapter:
    def __init__(self, mode: FixtureMode, tasks: dict[int, dict[str, str]] | None = None, *, released: bool = False):
        self.mode = mode
        self.writes: list[tuple[ExternalTaskRef, str]] = []
        self._version = {}
        self._tasks = {cid: {eid: "open" for eid in items} for cid, items in (tasks or {1: {"7": "open"}}).items()}
        self.capabilities = AdapterCapabilities(
            transition=mode is not FixtureMode.READ_ONLY, released=released, fixture_only=True
        )

    def _summary(self, ref: ExternalTaskRef) -> ExternalTaskSummary:
        if self.mode is FixtureMode.UNAVAILABLE:
            raise ProviderUnavailable(SourceAvailability.UNAVAILABLE)
        status = self._tasks[ref.connection_id][ref.external_id]
        return ExternalTaskSummary(
            ref, f"Issue {ref.external_id}", status, conflict_token=f"v{self._version.get(ref.key, 1)}"
        )

    async def list_tasks(self, connection_id, *, cursor=None, limit=50) -> ExternalTaskPage:
        if self.mode is FixtureMode.UNAVAILABLE:
            return ExternalTaskPage(availability=SourceAvailability.UNAVAILABLE, error_code="source_unavailable")
        ids = sorted(self._tasks.get(connection_id, {}))
        start = int(cursor or 0)
        chunk = ids[start : start + limit]
        nxt = str(start + limit) if start + limit < len(ids) else None
        return ExternalTaskPage(tuple(self._summary(ExternalTaskRef(connection_id, i)) for i in chunk), nxt)

    async def get_task(self, ref) -> ExternalTaskDetail:
        options = (TransitionOption("close", "Close", "done"),)
        return ExternalTaskDetail(self._summary(ref), options)

    async def transition(self, ref, transition_code, *, conflict_token, idempotency_key) -> TransitionResult:
        if self.mode is FixtureMode.UNAVAILABLE:
            raise ProviderUnavailable(SourceAvailability.UNAVAILABLE)
        if not self.capabilities.transition:
            raise ExternalTaskError("write_not_supported")
        if self.mode is FixtureMode.CONFLICT or conflict_token != self._summary(ref).conflict_token:
            return TransitionResult(TransitionOutcome.CONFLICT)
        if self.mode is FixtureMode.PENDING:
            return TransitionResult(TransitionOutcome.PENDING)
        self.writes.append((ref, transition_code))
        self._tasks[ref.connection_id][ref.external_id] = "done"
        self._version[ref.key] = self._version.get(ref.key, 1) + 1
        if self.mode is FixtureMode.UNKNOWN:
            return TransitionResult(TransitionOutcome.UNKNOWN)
        return TransitionResult(TransitionOutcome.SUCCEEDED, receipt=f"fixture:{idempotency_key}")
