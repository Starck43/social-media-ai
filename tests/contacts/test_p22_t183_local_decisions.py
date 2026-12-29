"""DB-exempt behavior checks for the dedicated local merge decision lane."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.contacts import decisions


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["approved", "rejected", "stale"])
async def test_resolution_is_terminal(monkeypatch, state):
    row = SimpleNamespace(state=state)
    authority = AsyncMock(return_value=(1, 2))
    merge = AsyncMock()
    monkeypatch.setattr(decisions, "_authority", authority)
    monkeypatch.setattr(decisions, "merge_contacts", merge)
    session = SimpleNamespace(scalar=AsyncMock(return_value=row), flush=AsyncMock())
    assert await decisions.decide_local_merge(session, 3, approve=True) == state
    merge.assert_not_awaited()
    authority.assert_awaited_once_with(session, write=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["approved", "rejected", "stale", "expired", "denied"])
async def test_only_fresh_explicit_approval_merges(monkeypatch, outcome):
    now = datetime.now(timezone.utc)
    row = SimpleNamespace(
        state="pending",
        expires_at=now + timedelta(hours=-1 if outcome == "expired" else 1),
        snapshot="before",
        source_contact_id=4,
        target_contact_id=5,
    )
    monkeypatch.setattr(decisions, "_authority", AsyncMock(return_value=(1, 2)))
    pair = AsyncMock(return_value=("after" if outcome == "stale" else "before", {}))
    monkeypatch.setattr(decisions, "_local_pair", pair)
    merge = AsyncMock()
    monkeypatch.setattr(decisions, "merge_contacts", merge)
    session = SimpleNamespace(scalar=AsyncMock(return_value=None if outcome == "denied" else row), flush=AsyncMock())
    if outcome == "denied":
        with pytest.raises(decisions.ContactDecisionUnavailable):
            await decisions.decide_local_merge(session, 3, approve=True)
    else:
        result = await decisions.decide_local_merge(session, 3, approve=outcome != "rejected")
        assert result == ("stale" if outcome == "expired" else outcome)
    if outcome == "approved":
        args = merge.await_args.kwargs
        assert (args["source_contact_id"], args["target_contact_id"], args["actor_id"]) == (4, 5, 2)
    else:
        merge.assert_not_awaited()
