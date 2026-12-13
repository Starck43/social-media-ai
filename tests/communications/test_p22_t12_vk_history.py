from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services.communications.vk_history import (
    VKHistoryItem,
    VKHistoryUnavailable,
    current_vk_history_reader,
    vk_history_envelopes,
    vk_history_grant,
    vk_history_reader_scope,
)


def test_vk_scope_requires_dedicated_grant_and_restores_missing_reader():
    grant = str(uuid4())
    connection = SimpleNamespace(
        provider_id="vk",
        auth_method="oauth_token",
        account_key="synthetic-account",
        owner_user_id=23,
        config={"vk_history": {"account_key": "synthetic-account", "owner_user_id": 23, "grant_id": grant}},
    )
    assert vk_history_grant(connection) is None
    connection.auth_method = "history_metadata"
    assert vk_history_grant(connection) == grant
    connection.owner_user_id = 24
    assert vk_history_grant(connection) is None
    connection.owner_user_id = 23
    connection.account_key = "another-account"
    assert vk_history_grant(connection) is None

    async def reader(**_scope):
        return []

    assert current_vk_history_reader() is None
    with vk_history_reader_scope(reader):
        assert current_vk_history_reader() is reader
    assert current_vk_history_reader() is None


def test_vk_history_keys_include_peer_and_grant_and_reject_inconsistent_duplicate():
    sent = datetime(2026, 8, 1, tzinfo=timezone.utc)
    window = {"start": sent - timedelta(days=1), "end": sent}
    grant = str(uuid4())
    inbound = VKHistoryItem(peer_id=73, message_id=1, sender_id=73, sent_at=sent, outgoing=False)
    outbound = VKHistoryItem(peer_id=74, message_id=1, sender_id=10, sent_at=sent, outgoing=True)
    messages = vk_history_envelopes(21, grant, [outbound, inbound, outbound], **window)
    assert [item.original_id for item in messages] == [f"vk:{grant}:73:1", f"vk:{grant}:74:1"]
    assert [item.chat_id for item in messages] == [f"{grant}:73", f"{grant}:74"]
    assert [item.original_url for item in messages] == ["https://vk.com/im?sel=73", "https://vk.com/im?sel=74"]
    assert [item.direction for item in messages] == ["inbound", "outbound"]
    assert [item.recipient for item in messages] == [None, "74"]
    assert all(
        item.subject is None and item.body_for_hash_only is None and item.content_hash is None for item in messages
    )

    forged = VKHistoryItem(peer_id=73, message_id=1, sender_id=80, sent_at=sent, outgoing=False)
    with pytest.raises(VKHistoryUnavailable, match="vk_history_conflicting_metadata"):
        vk_history_envelopes(21, grant, [inbound, forged], **window)
    with pytest.raises(VKHistoryUnavailable, match="vk_history_invalid_metadata"):
        vk_history_envelopes(21, grant, [{"text": "body", "id": 1}], **window)
    with pytest.raises(VKHistoryUnavailable, match="vk_history_invalid_metadata"):
        vk_history_envelopes(21, grant, [inbound], start=None, end=sent - timedelta(seconds=1))
