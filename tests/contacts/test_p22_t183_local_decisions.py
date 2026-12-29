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


def test_web_post_checks_csrf_and_active_workspace_then_returns_to_both_views(monkeypatch):
    from contextlib import asynccontextmanager

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.web import contacts

    @asynccontextmanager
    async def transaction():
        yield "fixture-session"

    propose = AsyncMock(return_value=3)
    resolve = AsyncMock(return_value="approved")
    monkeypatch.setattr(contacts, "local_merge_available", lambda: True)
    monkeypatch.setattr(contacts, "propose_local_merge", propose)
    monkeypatch.setattr(contacts, "decide_local_merge", resolve)
    monkeypatch.setattr(contacts, "async_session_maker", SimpleNamespace(begin=transaction))
    monkeypatch.setattr(contacts, "current_tenant_id", lambda: 7)
    monkeypatch.setattr(contacts, "ensure_csrf", lambda request, token: token == "fixture")
    app = FastAPI()
    app.include_router(contacts.router, prefix="/web")
    with TestClient(app, follow_redirects=False) as client:
        for overrides in ({"_csrf": "stale"}, {"workspace_id": 8}):
            payload = {"workspace_id": 7, "_csrf": "fixture", "source": 4, "target": 5} | overrides
            assert client.post("/web/contacts/review/propose", data=payload).status_code == 403
        propose.assert_not_awaited()
        row = client.post(
            "/web/contacts/review/propose",
            data={"workspace_id": 7, "_csrf": "fixture", "source": 4, "target": 5},
        )
        assert row.status_code == 303 and row.headers["location"] == "/web/contacts#contact-merge-review"
        propose.assert_awaited_once_with("fixture-session", 4, 5)
        resolve.assert_not_awaited()
        for origin, location in (("contacts", "/web/contacts"), ("today", "/web/")):
            row = client.post(
                "/web/contacts/review/3",
                data={"workspace_id": 7, "_csrf": "fixture", "decision": "approve", "origin": origin},
            )
            assert row.status_code == 303 and row.headers["location"] == location
        assert all(call.args == ("fixture-session", 3) for call in resolve.await_args_list)


@pytest.mark.asyncio
async def test_pre_f1_or_disabled_never_loads_rows_or_merges(monkeypatch):
    actor = AsyncMock()
    merge = AsyncMock()
    monkeypatch.setattr(decisions, "actor_identity", actor)
    monkeypatch.setattr(decisions, "merge_contacts", merge)
    # A branch without F1 must fail even if someone explicitly changes the flag.
    monkeypatch.setattr(decisions, "Contact", SimpleNamespace())
    monkeypatch.setattr(decisions.settings, "CONTACT_LOCAL_MERGE_ENABLED", True)
    assert not decisions.local_merge_available()
    with pytest.raises(PermissionError):
        await decisions.propose_local_merge(object(), 4, 5)
    with pytest.raises(PermissionError):
        await decisions.decide_local_merge(object(), 3, approve=True)
    assert await decisions.review_context() == {}
    actor.assert_not_awaited()
    merge.assert_not_awaited()
    from app.agent.toolset.communications import propose_contact_merge

    assert (await propose_contact_merge(4, 5))["merged"] is False


@pytest.mark.asyncio
async def test_detached_imported_record_is_never_local_even_if_no_links_remain(monkeypatch):
    from sqlalchemy import Boolean, Integer
    from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

    class TestBase(DeclarativeBase):
        pass

    class FixtureContact(TestBase):
        __tablename__ = "fixture_contact"
        id: Mapped[int] = mapped_column(Integer, primary_key=True)
        tenant_id: Mapped[int] = mapped_column(Integer)
        workspace_shared: Mapped[bool] = mapped_column(Boolean)

    monkeypatch.setattr(decisions, "Contact", FixtureContact)
    monkeypatch.setattr(decisions.settings, "CONTACT_LOCAL_MERGE_ENABLED", True)
    assert decisions.local_merge_available()
    rows = [
        SimpleNamespace(id=4, merged_into_id=None, workspace_shared=False),
        SimpleNamespace(id=5, merged_into_id=None, workspace_shared=True),
    ]
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: rows)),
        scalar=AsyncMock(return_value=None),
    )
    with pytest.raises(decisions.ContactDecisionUnavailable):
        await decisions._local_pair(session, 7, 4, 5, lock=True)
    session.scalar.assert_not_awaited()
    stmt = session.scalars.await_args.args[0]
    compiled = str(stmt)
    assert "workspace_shared IS true" in compiled
    assert "FOR UPDATE" in compiled


def test_disabled_post_does_not_open_session(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.web import contacts

    monkeypatch.setattr(contacts, "local_merge_available", lambda: False)
    monkeypatch.setattr(contacts, "ensure_csrf", lambda request, token: True)
    monkeypatch.setattr(contacts, "current_tenant_id", lambda: 7)
    app = FastAPI()
    app.include_router(contacts.router, prefix="/web")
    with TestClient(app) as client:
        for path, fields in (
            ("propose", {"source": 4, "target": 5}),
            ("3", {"decision": "approve", "origin": "today"}),
        ):
            assert (
                client.post(
                    "/web/contacts/review/" + path, data={"workspace_id": 7, "_csrf": "ok", **fields}
                ).status_code
                == 403
            )
