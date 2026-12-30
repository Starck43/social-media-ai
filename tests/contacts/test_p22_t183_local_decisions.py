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
    flash = __import__("unittest.mock", fromlist=["Mock"]).Mock()
    monkeypatch.setattr(contacts, "add_flash", flash)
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
        for origin, location, choice in (("contacts", "/web/contacts", "approve"), ("today", "/web/", "reject")):
            row = client.post(
                "/web/contacts/review/3",
                data={"workspace_id": 7, "_csrf": "fixture", "decision": choice, "origin": origin},
            )
            assert row.status_code == 303 and row.headers["location"] == location
        assert all(call.args == ("fixture-session", 3) for call in resolve.await_args_list)
        assert [call.kwargs["approve"] for call in resolve.await_args_list] == [True, False]
        assert all("Объединение подтверждено" in call.args[2] for call in flash.call_args_list)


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


@pytest.mark.asyncio
async def test_advisory_discovery_and_forced_dispatch_never_reach_writer(monkeypatch):
    from app.agent import runtime

    name = "propose_contact_merge"
    assert name not in {item["function"]["name"] for item in runtime._advisory_only_tools(runtime.tool_specs_for(None))}
    writer = AsyncMock(side_effect=AssertionError("Must not create decision"))
    refresh = AsyncMock(side_effect=AssertionError("Must deny before refresh"))
    monkeypatch.setattr(decisions, "propose_local_merge", writer)
    monkeypatch.setattr(runtime, "refresh_runtime_identity", refresh)
    output, stopped = await runtime._dispatch_or_stage(
        SimpleNamespace(channel="web", chat_id="7", state={}),
        name,
        {"source_contact_id": 4, "target_contact_id": 5},
        "forced",
        None,
        advisory_only=True,
    )
    assert "advisory_write_blocked" in output and not stopped
    writer.assert_not_awaited()
    refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_approval_expiring_while_acquiring_pair_locks_does_not_merge(monkeypatch):
    now = datetime.now(timezone.utc)
    row = SimpleNamespace(
        state="pending",
        expires_at=now + timedelta(seconds=60),
        snapshot="before",
        source_contact_id=4,
        target_contact_id=5,
    )

    clock = SimpleNamespace(now=now)

    class ReviewClock:
        @staticmethod
        def now(tz):
            return clock.now

    monkeypatch.setattr(decisions, "datetime", ReviewClock)

    async def lock_wait(*args, **kwargs):
        clock.now = now + timedelta(seconds=61)
        return "before", {}

    monkeypatch.setattr(decisions, "_authority", AsyncMock(return_value=(1, 2)))
    monkeypatch.setattr(decisions, "_local_pair", lock_wait)
    merge = AsyncMock()
    monkeypatch.setattr(decisions, "merge_contacts", merge)
    session = SimpleNamespace(scalar=AsyncMock(return_value=row), flush=AsyncMock())
    assert await decisions.decide_local_merge(session, 3, approve=True) == "stale"
    merge.assert_not_awaited()


@pytest.mark.asyncio
async def test_related_planner_event_blocks_pair_after_proposal(monkeypatch):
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
    rows = [SimpleNamespace(id=cid, merged_into_id=None, workspace_shared=True) for cid in (4, 5)]
    approval = SimpleNamespace(
        state="pending",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        source_contact_id=4,
        target_contact_id=5,
        snapshot="before",
    )

    async def scalar(query):
        sql = str(query)
        if "contact_merge_decisions" in sql:
            return approval
        if "planner_event_runs" in sql:
            return 4
        return None

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar),
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: rows)),
        flush=AsyncMock(),
    )
    monkeypatch.setattr(decisions, "_authority", AsyncMock(return_value=(1, 2)))
    merge = AsyncMock()
    monkeypatch.setattr(decisions, "merge_contacts", merge)
    assert await decisions.decide_local_merge(session, 3, approve=True) == "stale"
    assert any("planner_event_runs" in str(c.args[0]) for c in session.scalar.await_args_list)
    merge.assert_not_awaited()


@pytest.mark.asyncio
async def test_hidden_pending_slots_are_reclaimed(monkeypatch):
    expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    rows = [
        SimpleNamespace(
            id=cid,
            state="pending",
            expires_at=expiry,
            source_contact_id=cid + 30,
            target_contact_id=200,
            snapshot="old",
        )
        for cid in range(1, decisions.MAX_PENDING + 1)
    ]

    async def pair(session, tenant, source, target, *, lock):
        if source == 31:
            raise decisions.ContactDecisionUnavailable()
        return "old", {}

    monkeypatch.setattr(decisions, "_local_pair", pair)
    session = SimpleNamespace(
        execute=AsyncMock(),
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: rows)),
    )
    monkeypatch.setattr(decisions, "_authority", AsyncMock(return_value=(7, 6)))
    added = []

    def add(row):
        added.append(row)

    async def flush():
        added[0].id = 1001

    session.add, session.flush = add, flush
    assert await decisions.propose_local_merge(session, 999, 1000) == 1001
    assert rows[0].state == "stale"
    assert all(row.state == "pending" for row in rows[1:])
    assert len(added) == 1 and added[0].state == "pending"


@pytest.mark.asyncio
async def test_search_spans_authorized_keyset_pages_not_directory_limit(monkeypatch):
    from sqlalchemy import Boolean, Integer
    from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

    class TestBase(DeclarativeBase):
        pass

    class FixtureContact(TestBase):
        __tablename__ = "fixture_contact_search"
        id: Mapped[int] = mapped_column(Integer, primary_key=True)
        tenant_id: Mapped[int] = mapped_column(Integer)
        workspace_shared: Mapped[bool] = mapped_column(Boolean)
        merged_into_id: Mapped[int | None] = mapped_column(Integer)

    monkeypatch.setattr(decisions, "Contact", FixtureContact)
    monkeypatch.setattr(decisions, "_authority", AsyncMock(return_value=(7, 6)))
    monkeypatch.setattr(decisions, "local_merge_extra_predicates", lambda: [])
    rows = [SimpleNamespace(id=cid, display_name_encrypted="Other", created_at=None) for cid in range(500, 299, -1)]
    later = SimpleNamespace(id=95, display_name_encrypted="Same name", created_at=None)
    session = SimpleNamespace(
        scalars=AsyncMock(
            side_effect=[
                SimpleNamespace(all=lambda: rows),
                SimpleNamespace(all=lambda: [later]),
            ]
        )
    )
    first = await decisions.search_local_merge_choices(session, query="same")
    assert first == {"items": [], "next_before_id": 301}
    second = await decisions.search_local_merge_choices(session, query="same", before_id=first["next_before_id"])
    assert [item["id"] for item in second["items"]] == [95]
    query = str(session.scalars.await_args.args[0])
    assert "workspace_shared IS true" in query and "tenant_id" in query and "id <" in query


def test_search_rejects_stale_workspace_before_read(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.web import contacts

    search = AsyncMock(side_effect=AssertionError("Must not search another workspace"))
    monkeypatch.setattr(contacts, "search_local_merge_choices", search)
    monkeypatch.setattr(contacts, "local_merge_available", lambda: True)
    monkeypatch.setattr(contacts, "ensure_csrf", lambda request, token: token == "fixture")
    monkeypatch.setattr(contacts, "current_tenant_id", lambda: 7)
    app = FastAPI()
    app.include_router(contacts.router, prefix="/web")
    with TestClient(app) as client:
        for workspace, token in ((8, "fixture"), (7, "stale")):
            result = client.post(
                "/web/contacts/review/choices",
                data={
                    "workspace_id": workspace,
                    "_csrf": token,
                    "query": "same",
                    "before_id": 99,
                },
            )
            assert result.status_code == 403
    search.assert_not_awaited()
