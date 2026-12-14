"""Offline checks for the destructive source action. No DB, models or providers."""

import pytest
from itsdangerous import TimestampSigner

from app.services.collection.source_delete_review import Review, review_message

__source_only__ = True


def _review(**changes):
    return Review(
        **{
            "tenant": 5,
            "actor": 6,
            "source_id": 7,
            "state": "source-snapshot",
            "links": ((25, 30), (26, 31)),
            "bindings": ((23, 3, "private-binding"),),
            "analytics": (2, "first digest"),
            **changes,
        }
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"tenant": 8},
        {"actor": 8},
        {"source_id": 8},
        {"state": "replaced"},
        {"links": ((25, 30), (26, 32))},
        {"bindings": ((23, 4, "private-binding"),)},
        {"analytics": (2, "same count, different IDs")},
    ],
)
def test_review_is_bound_to_the_complete_snapshot(changes):
    original = _review()
    token = original.sign()
    assert original.matches(token)
    assert not _review(**changes).matches(token)
    assert not original.matches(token + "bad")
    assert not original.matches("")
    assert review_message(token) == original.message()
    assert "private-binding" not in original.message() and "25" not in original.message()


def test_expired_review_must_be_repeated(monkeypatch):
    stamp = TimestampSigner.get_timestamp
    token = _review().sign()
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: stamp(self) + 601)
    assert not _review().matches(token)
    assert not review_message(token)


@pytest.mark.asyncio
async def test_runtime_stages_only_server_generated_review(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.agent import runtime
    from app.agent.identity import RuntimeIdentity
    from app.agent.toolset import sources
    from app.core.access_catalog import workspace_grants
    from app.core.tenant_context import tenant_scope

    actor = SimpleNamespace(id=6, is_active=True)
    identity = RuntimeIdentity(
        tenant_id=5,
        user_id=6,
        membership_id=21,
        channel="web",
        chat_id="chat",
        external_user_id="6",
        membership_role_id=41,
        user_role_id=1,
        is_owner=True,
        user=actor,
        workspace_role_codename="owner",
        ai_chat_enabled=True,
        member_grants=workspace_grants("owner"),
    )
    session = SimpleNamespace(id=12, is_active=True, tenant_id=5, channel="web", chat_id="chat", state={})
    token = _review().sign()
    snapshot = AsyncMock(return_value={"confirmation": token})
    stage = AsyncMock()
    monkeypatch.setattr(runtime, "refresh_runtime_identity", AsyncMock(return_value=identity))
    monkeypatch.setattr(runtime, "_set_pending", stage)
    monkeypatch.setattr(sources, "preview_source_delete", snapshot)

    async def dispatch(**arguments):
        with tenant_scope(5):
            return await runtime._dispatch_or_stage(session, "source_delete", arguments, "test-call", identity)

    text, stop = await dispatch(source_id=7, confirmation=token)
    assert stop and "только номер" in text
    snapshot.assert_not_awaited()
    stage.assert_not_awaited()
    text, stop = await dispatch(source_id=7)
    assert stop and "приостановленных задач: 2" in text and token not in text
    staged = stage.await_args.args[1]
    assert staged["args"] == {"source_id": 7, "confirmation": token}
    session.state["pending_confirmation"] = staged
    assert "повторно не создано" in (await dispatch(source_id=7))[0]
    snapshot.return_value = {"error": "Занят"}
    assert (await dispatch(source_id=7)) == ("Занят", True)
    stage.assert_awaited_once()


@pytest.mark.asyncio
async def test_retention_query_compiles_for_postgres_without_loading_run_history():
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects.postgresql.asyncpg import dialect

    from app.services.collection.source_deletion import _retained

    session = AsyncMock()
    session.scalars.return_value = []
    session.scalar.return_value = True
    assert await _retained(session, 5, 7)
    sql = str(session.scalar.await_args.args[0].compile(dialect=dialect()))
    assert "jsonb_path_query_array" in sql and "task_bindings" in sql and "bot_actions" in sql
    assert "admitted_inputs_encrypted" not in sql


def test_legacy_task_names_and_ids_are_not_in_the_review():
    from app.services.collection.source_delete_review import blocked_message
    from app.services.collection.source_deletion import SourceDeleteBlocked, TaskRef

    block = SourceDeleteBlocked(
        7, "name", active_tasks=(TaskRef(12345, "secret"),), last_source_tasks=(TaskRef(6789, "hidden"),)
    )
    detail = blocked_message(block)
    assert "Активных задач: 1" in detail and "останутся: 1" in detail
    assert all(private not in detail for private in ("secret", "hidden", "12345", "6789"))
